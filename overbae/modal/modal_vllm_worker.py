"""Modal vLLM workers + management API for the serverless inference platform.

``InferenceAPIServer`` (CPU-only) is the single entry point from the Django backend: it registers
models, deletes weights from the shared volume, and can proxy inference. One GPU worker class per
tier sits behind it, and each parametrized instance is its own container pool.

Modal secrets, under secret name "overmind-inference":
  WORKER_API_KEY    — worker-to-worker bearer token (optional)
  INFERENCE_API_KEY — bearer token for InferenceAPIServer HTTP endpoints

Deploy:
  modal deploy overbae/modal/modal_vllm_worker.py --env overmind-dev
"""

import asyncio
import contextlib
import functools
import inspect
import json
import os
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

import modal

from modal_shared import container_meter
from modal_shared.context_budget import (
    CONTEXT_BUDGET_MESSAGE,
    completion_body,
    is_context_limit_error,
)
from modal_shared.operational_events import STORE, Journal, pool_key
from modal_shared.serving.args import lora_load_request
from modal_shared.serving.artifacts import BASE_MANIFEST, read_base_manifest
from modal_shared.serving.decision_http import clef2_serve_command, gavel_serve_command
from modal_shared.serving.sglang import select_sglang_adapter

MODAL_ENVIRONMENT = os.environ.get("MODAL_ENVIRONMENT", "overmind-dev")


def _adapter_spec(model_path: str, base_identity: str):
    """Family for a runtime adapter load.

    ``base_identity`` is the sealed digest. Family patterns match the repo id.
    """
    from modal_shared.modelfam import resolve

    repo = ""
    base = Path(WEIGHTS_MOUNT) / model_path
    if (base / BASE_MANIFEST).is_file():
        repo = read_base_manifest(base)["repo"]
    return resolve(repo or base_identity)


def _serve_process_env(engine: str, spec) -> dict | None:
    name = spec.sglang_process_env if str(engine).startswith("sglang") else spec.vllm_process_env
    if not name:
        return None
    import importlib

    return importlib.import_module(name).process_env()


IS_DEV = MODAL_ENVIRONMENT == "overmind-dev"

MINUTES = 60  # seconds

SCALEDOWN_WINDOW_SECONDS = 2 * MINUTES

# Big models pay minutes to reload, so they stay up far longer before being reclaimed.
LARGE_SCALEDOWN_WINDOW_SECONDS = 15 * MINUTES
# Pack concurrent requests onto one warm GPU (vLLM continuous batching) instead of
# eagerly spinning replicas: without a high target plus the max_containers cap, a
# burst of 3–4 inputs against a cold pool fans out into N GPUs. Each parametrized
# instance is its own pool, so this caps GPUs per deployed model, not globally.
MAX_CONCURRENT_INPUTS = 32  # hard ceiling per container (= vLLM --max-num-seqs)
TARGET_CONCURRENT_INPUTS = 28  # autoscaler only adds a replica near this load
MAX_CONTAINERS_PER_MODEL = 1  # queue excess; raise if sustained load needs fan-out

VLLM_PORT = 8000


def _load_boot_lora(*, name: str, path: str, admin_key: str) -> None:
    payload = json.dumps({"lora_name": name, "lora_path": path}).encode()
    headers = {"Content-Type": "application/json"}
    if admin_key:
        headers["Authorization"] = f"Bearer {admin_key}"
    request = urllib.request.Request(
        f"http://localhost:{VLLM_PORT}/load_lora_adapter",
        data=payload,
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=300) as response:  # noqa: S310
            text = response.read().decode()
    except urllib.error.HTTPError as exc:
        text = exc.read().decode()
        raise RuntimeError(f"loading adapter {name!r} failed: {exc.code} {text[:500]}") from exc
    print(f"[serve] adapter {name!r} ready from {path}: {text[:200]}")


def _request_body(worker, path: str, body: bytes, adapter) -> bytes:
    prepared = completion_body(path, body)
    engine = str(getattr(worker, "engine", "vllm"))
    if engine.startswith("sglang") and path in {"/v1/chat/completions", "/v1/completions"}:
        name = adapter[0] if adapter else getattr(worker, "_boot_lora_name", "")
        if name:
            return select_sglang_adapter(prepared, name)
    return prepared


def _server_admin_key(proc) -> str:
    """The key the SGLang child was actually started with, not a later import's secret."""
    if proc is None or proc.poll() is not None:
        return ""
    try:
        raw = Path(f"/proc/{proc.pid}/environ").read_bytes()
    except OSError:
        return ""
    for item in raw.split(b"\0"):
        if item.startswith(b"SGLANG_ADMIN_API_KEY="):
            return item.split(b"=", 1)[1].decode()
    return ""


def _local_vllm_headers(worker, headers: dict) -> dict:
    safe = {k: v for k, v in headers.items() if k.lower() not in ("host", "content-length")}
    key = os.environ.get("INFERENCE_API_KEY", "")
    if key and getattr(worker, "direct_vllm", False):
        safe["authorization"] = f"Bearer {key}"
    return safe


# NemotronH/Mamba-hybrid checkpoints can need 15-20+ min to become healthy on a cold
# container: large weight download plus Triton SSM-kernel autotuning on first call
# (vllm-project/vllm#34399). The ceiling must leave margin between _wait_for_vllm timing
# out and Modal killing the function, which surfaces as a job stuck "warming" forever
# instead of a clear error.
WORKER_TIMEOUT_SECONDS = 40 * MINUTES

# modal_shared lives outside overbae on purpose — see modal_sft_worker.py.
from modal_shared.modelfam import serve_image_key  # noqa: E402
from modal_shared.shared import (  # noqa: E402
    ADAPTER_PATH_HEADER,
    BASE_IDENTITY_HEADER,
    GPU_TYPE_HEADER,
    INFERENCE_APP_NAME,
    LORA_RANK_HEADER,
    MAX_MODEL_LEN_HEADER,
    SERVE_IMAGE_HEADER,
    WEIGHTS_MOUNT,
    WEIGHTS_PATH_HEADER,
    base_pool_name,
    parse_routing_headers,
    rel_weights_path,
    resolve_inference_url,
    worker_cls_name,
)

weights_vol = modal.Volume.from_name("overmind-weights", create_if_missing=True)
artifacts_vol = modal.Volume.from_name("overmind-inference-artifacts", create_if_missing=True)
ARTIFACTS_MOUNT = "/inference-artifacts"

from modal_shared.images.serve import (  # noqa: E402
    LORA_SERVE_IMAGES,
    SERVE_IMAGES,
    api_server_image,
    dedicated_sglang_image,
    dedicated_sglang_inkling_image,
    dedicated_sglang_kev_image,
    dedicated_sglang_qwen4_image,
    dedicated_vllm_image,
    dedicated_vllm_lfm3_image,
    dedicated_vllm_minicpm_image,
)
from modal_shared.stacks import (  # noqa: E402
    GPU_TIER,
    SERVE_CLEF2,
    SERVE_GAVEL,
    WORKER_CLS,
    WORKER_MEMORY_MIB,
)

APP_NAME = INFERENCE_APP_NAME
app = modal.App(APP_NAME)

inference_secret = modal.Secret.from_name("overmind-inference")

_volume_mounts = {WEIGHTS_MOUNT: weights_vol}


def _vllm_control(path: str):
    request = urllib.request.Request(
        f"http://127.0.0.1:{VLLM_PORT}{path}",
        data=b"",
        headers={"content-type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=WORKER_TIMEOUT_SECONDS) as response:
        body = response.read()
        return json.loads(body) if body else None


def _engine_log_tail(proc: subprocess.Popen | None) -> str:
    handle = getattr(proc, "_overmind_log", None) if proc is not None else None
    if handle is None:
        return ""
    handle.flush()
    path = getattr(handle, "name", "")
    try:
        text = Path(path).read_text(errors="replace")
    except OSError:
        return ""
    return text[-4000:]


def _wait_for_vllm(
    timeout: int = 30 * MINUTES, *, proc: subprocess.Popen | None = None, journal=None
) -> None:
    """A ``proc`` that exits before health is ready (OOM, bad weights, engine init crash) fails
    immediately rather than burning the full timeout, which leaves a GPU container hanging while
    Modal retries the input behind it."""
    import urllib.error
    import urllib.request

    url = f"http://localhost:{VLLM_PORT}/health"
    started = time.monotonic()
    deadline = started + timeout
    reported_at = started - 15
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            tail = _engine_log_tail(proc)
            detail = f"\n{tail}" if tail else ""
            raise RuntimeError(
                f"engine exited before becoming healthy (exit_code={proc.returncode}){detail}"
            )
        now = time.monotonic()
        if journal and now - reported_at >= 15:
            journal.emit(
                "waiting_for_engine", process_alive=proc is not None, elapsed_seconds=now - started
            )
            reported_at = now
        try:
            with urllib.request.urlopen(url, timeout=5) as r:
                if r.status == 200:
                    return
        except urllib.error.HTTPError as exc:
            # 503 is vLLM's not-ready response while the engine is still loading.
            if exc.code != 503:
                detail = exc.read().decode(errors="replace")[:800]
                tail = _engine_log_tail(proc)
                raise RuntimeError(f"engine health {exc.code}: {detail}\n{tail[-1500:]}") from exc
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(3)
    raise RuntimeError(f"vLLM did not become healthy within {timeout}s")


def _make_worker_health_app():
    """Kept only so ``_resolve_worker_url`` can mint a stable URL string for the registry. Real
    traffic on the shared pool goes through the ``infer`` RPC."""
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    async def health(_request):
        return JSONResponse({"ok": True})

    return Starlette(routes=[Route("/health", health)])


def _rewrite_legacy_layer_types(cfg_path: Path, *, _json) -> None:
    """transformers≥5.11 dropped ``attention`` from allowed layer_types; old FT configs still use it."""
    if not cfg_path.is_file():
        return
    try:
        cfg = _json.loads(cfg_path.read_text())
    except (OSError, _json.JSONDecodeError, TypeError):
        return
    changed = False

    def _walk(obj: object) -> None:
        nonlocal changed
        if not isinstance(obj, dict):
            return
        types = obj.get("layer_types")
        if isinstance(types, list) and any(t == "attention" for t in types):
            obj["layer_types"] = ["full_attention" if t == "attention" else t for t in types]
            changed = True
        for v in obj.values():
            if isinstance(v, dict):
                _walk(v)

    _walk(cfg)
    if not changed:
        return
    cfg_path.write_text(_json.dumps(cfg, indent=2) + "\n")
    print("[vLLM] rewrote layer_types attention → full_attention")


def _serve_image_for(*, hinted: str = "") -> str:
    return hinted or "vllm"


# Identity is immutable once a base is sealed. Read it through the volume API: reload()
# on this mount fails while another concurrent request still has a checkpoint file open.
_base_identities: dict[str, str] = {}


def _store_base_identity(model_path: str, raw: bytes) -> str:
    identity = json.loads(raw).get("identity")
    if not isinstance(identity, str) or not identity:
        raise RuntimeError(f"Serving base manifest has no identity: {model_path}")
    _base_identities[model_path] = identity
    return identity


def _base_identity(model_path: str) -> str:
    cached = _base_identities.get(model_path)
    if cached:
        return cached
    raw = b"".join(weights_vol.read_file(f"{model_path}/{BASE_MANIFEST}"))
    return _store_base_identity(model_path, raw)


async def _base_identity_aio(model_path: str) -> str:
    cached = _base_identities.get(model_path)
    if cached:
        return cached
    raw = b"".join(
        [chunk async for chunk in weights_vol.read_file.aio(f"{model_path}/{BASE_MANIFEST}")]
    )
    return _store_base_identity(model_path, raw)


def _make_worker(
    *,
    gpu_type: str,
    model_path: str,
    model_name: str,
    max_model_len: int,
    serve_image: str = "vllm",
    enable_lora: bool = False,
    max_lora_rank: int = 16,
    base_identity: str = "",
    adapter_path: str = "",
):
    cls_name = worker_cls_name(gpu_type, serve_image, enable_lora=enable_lora)
    worker_cls = modal.Cls.from_name(APP_NAME, cls_name)
    identity = {}
    if enable_lora:
        identity["base_identity"] = base_identity or _base_identity(model_path)
    if adapter_path:
        identity["adapter_path"] = adapter_path
    return worker_cls(
        model_path=model_path,
        model_name=model_name,
        max_model_len=max_model_len,
        enable_lora=enable_lora,
        max_lora_rank=max_lora_rank,
        **identity,
    ), cls_name


def _billing_ref(worker, kwargs) -> str:
    """The deployment a request serves: its adapter's served name on a shared base, else the
    container's own model. A ref the API sends overrides it, as for an evaluation's calls."""
    headers = {key.lower(): value for key, value in (kwargs.get("headers") or {}).items()}
    adapter = kwargs.get("adapter")
    served = adapter[0] if adapter else getattr(worker, "model_name", "")
    return headers.get(container_meter.REF_HEADER) or f"served_model:{served}"


def _meter(worker, kwargs):
    return container_meter.serving(
        _billing_ref(worker, kwargs),
        function=type(worker).__name__,
        cpu=getattr(worker, "meter_cpu", None),
        memory_gib=getattr(worker, "meter_memory_gib", None),
    )


def _metered(method):
    """Count a request's seconds toward the deployment it serves (modal_shared/container_meter)."""
    if inspect.isasyncgenfunction(method):

        @functools.wraps(method)
        async def stream(self, **kwargs):
            with _meter(self, kwargs):
                async for item in method(self, **kwargs):
                    yield item

        return stream

    @functools.wraps(method)
    async def call(self, **kwargs):
        with _meter(self, kwargs):
            return await method(self, **kwargs)

    return call


def _visible_completion(model_path: str, body: bytes) -> bytes:
    from modal_shared.modelfam import resolve
    from modal_shared.modelfam.chat_template import strip_cohere_text_channel

    if resolve(model_path).key != "north":
        return body
    return strip_cohere_text_channel(body)


class _BaseVLLMWorker:
    """Shared vLLM lifecycle for GPU workers.

    ``@enter`` must never raise: Modal retries enter failures forever,
    ignoring ``retries=0``. ``_startup_error`` is recorded instead and fails once in ``infer``.
    Uses ``@modal.asgi_app()`` because ``@modal.web_server`` does not support parametrized classes.
    """

    model_path: str = modal.parameter()
    model_name: str = modal.parameter()
    max_model_len: int = modal.parameter(default=8192)
    # Shared-base mode: model_path is a stock base and the adapters that ride on it arrive at
    # runtime. Both are parameters because both change the vLLM argv, and a Modal parameter set
    # is what separates one container pool from another — every deployment sharing this base,
    # tier and rank lands in the same pool and so shares its warm containers.
    enable_lora: bool = modal.parameter(default=False)
    max_lora_rank: int = modal.parameter(default=16)
    snapshot_weights = False

    def startup(self) -> None:
        """Never raise here, and never call ``stop_fetching_inputs`` here either: that exits
        before the input is consumed, which triggers a reschedule just as an enter failure does."""
        self._start()

    def _start_journal(self):
        self._journal = Journal(
            pool_key(
                type(self).__name__,
                self.model_path,
                self.max_model_len,
                self.enable_lora,
                self.max_lora_rank,
            )
        )

    def _start(self) -> None:
        self._start_journal()
        self._journal.emit("starting_engine")
        self._startup_error: str | None = None
        self._loaded_adapters: set[str] = set()
        self._adapter_lock = None
        try:
            self._startup_inner(_json=json, _os=os)
            self._journal.emit("engine_ready")
        except Exception as e:
            self._fail_startup(e)

    def _fail_startup(self, error) -> None:
        if getattr(self, "_journal", None):
            self._journal.emit("startup_failed", error_code="worker_startup_failed")
        proc = getattr(self, "_proc", None)
        if proc is not None and proc.poll() is None:
            proc.kill()
        self._startup_error = (
            f"vLLM startup failed for model_name={self.model_name!r} "
            f"model_path={self.model_path!r}: {error}"
        )
        print(f"[vLLM] {self._startup_error}")

    def _ensure_ready(self) -> None:
        err = getattr(self, "_startup_error", None)
        if err:
            with contextlib.suppress(Exception):
                modal.experimental.stop_fetching_inputs()
            raise RuntimeError(err)

    def _startup_inner(self, *, _json, _os) -> None:
        # model_path is stored without the /weights/ prefix, because slashes break Modal
        # URL params in parametrized classes.
        full_path = f"{WEIGHTS_MOUNT}/{self.model_path}"

        # /sleep and /wake_up exist only in dev mode, and a snapshot engine calls both.
        # Dev mode also returns exception stacks to clients. Staging matches production.
        needs_dev_routes = self.snapshot_weights or getattr(self, "snapshot_engine", False)
        _os.environ["VLLM_SERVER_DEV_MODE"] = "1" if needs_dev_routes or IS_DEV else "0"

        # A container's Volume mount is a point-in-time view, so weights RegisterAPIServer
        # commits after this container is scheduled stay invisible until reload(). Deploy
        # uses exactly that ordering — write weights, then drive a worker.
        self._journal.emit("refreshing_volumes")
        weights_vol.reload()

        # Fail before allocating GPU/vLLM when the weights are genuinely gone, or a bad
        # param-set crash-loops the input backlog for minutes per attempt.
        self._journal.emit("validating_weights")
        if not _os.path.isdir(full_path):
            raise RuntimeError(
                f"weights missing at {full_path} (model_name={self.model_name!r}); "
                "refusing to start — re-register the deployment"
            )
        from modal_shared.serving.fp8_names import rewrite_unsloth_fp8

        source = Path(full_path)
        source_repo = ""
        manifest_path = source / BASE_MANIFEST
        if manifest_path.is_file():
            source_repo = _json.loads(manifest_path.read_text()).get("repo") or ""
        rewritten = rewrite_unsloth_fp8(source)
        if rewritten != Path(full_path):
            print(f"[vLLM] renamed Unsloth FP8 scales in {rewritten}")
            weights_vol.commit()
            # Commit publishes the shards. The mount still has the writable
            # copy until reload, and publication rejects that copy.
            weights_vol.reload()
            full_path = str(rewritten)

        adapter_rel = getattr(self, "adapter_path", "") or ""
        # The staged dir has no .meta.json repo, so the draft map would miss.
        folded_repo = ""
        base_path = Path(full_path)
        if adapter_rel and (base_path / BASE_MANIFEST).is_file():
            folded_repo = read_base_manifest(base_path)["repo"]

        if not self.enable_lora:
            _rewrite_legacy_layer_types(Path(full_path) / "config.json", _json=_json)

        meta_path = f"{full_path}/.meta.json"
        quantization = None
        base_model = ""
        if _os.path.exists(meta_path):
            try:
                with open(meta_path) as _f:
                    meta = _json.loads(_f.read())
                quantization = meta.get("quantization")
                base_model = meta.get("base_model") or ""
            except Exception:
                pass
        if not base_model:
            base_model = folded_repo
        if not base_model and ".base_models/" in self.model_path:
            slug = self.model_path.split(".base_models/", 1)[1].split("/", 1)[0]
            base_model = slug.replace("--", "/", 1)
        engine = getattr(self, "engine", "vllm")
        if adapter_rel and engine == "clef2":
            self._clef2_adapter = str(Path(WEIGHTS_MOUNT) / adapter_rel)
            contract = _json.loads((Path(self._clef2_adapter) / "decision.json").read_text())
            if (
                read_base_manifest(Path(full_path))["identity"]
                != contract["training"]["base_identity"]
            ):
                raise RuntimeError("Clef-2 base revision differs from the trained checkpoint")
        elif adapter_rel and engine == "gavel":
            self._gavel_adapter = str(Path(WEIGHTS_MOUNT) / adapter_rel)
            contract = _json.loads((Path(self._gavel_adapter) / "decision.json").read_text())
            if (
                read_base_manifest(Path(full_path))["identity"]
                != contract["training"]["base_identity"]
            ):
                raise RuntimeError("Gavel base revision differs from the trained checkpoint")
        elif adapter_rel:
            adapter_dir = Path(WEIGHTS_MOUNT) / adapter_rel
            if (adapter_dir / "head.pt").is_file():
                full_path = str(adapter_dir)
                self._kev_checkpoint = full_path
            elif engine.startswith("sglang"):
                from modal_shared.modelfam import resolve
                from modal_shared.serving.merge import write_folded_checkpoint
                from modal_shared.serving.sglang import BOOT_ADAPTER_NAME, normalize_sglang_adapter

                spec = resolve(base_model or folded_repo)
                staged_adapter = Path("/tmp/overmind-fold-adapter")
                if staged_adapter.exists():
                    shutil.rmtree(staged_adapter)
                shutil.copytree(adapter_dir, staged_adapter)
                keep = spec.sglang_adapter_targets or spec.lora_target_modules or ""
                if keep:
                    normalize_sglang_adapter(staged_adapter, keep_targets=keep)
                if spec.sglang_runtime_lora:
                    # Packed experts have no bf16 base tensor. The server loads this file.
                    self.enable_lora = True
                    self._boot_lora_name = BOOT_ADAPTER_NAME
                    self._boot_lora_path = str(staged_adapter)
                else:
                    folded = Path("/tmp/overmind-folded")
                    write_folded_checkpoint(base_path, staged_adapter, folded)
                    full_path = str(folded)
                    print(f"[serve] folded {adapter_dir} into {folded}")
            else:
                if (adapter_dir / "joint_head.safetensors").is_file():
                    raise RuntimeError("A Clef fine-tune serves its merged checkpoint on SGLang")
                from modal_shared.serving.stage import stage_base

                staged = stage_base(base_path, adapter_dir, Path("/tmp/overmind-serve"))
                _os.environ["OVERMIND_FOLD_ADAPTER"] = str(adapter_dir)
                print(f"[vLLM] folding {adapter_dir} while reading {base_path}")
                full_path = str(staged)

        # Runtime adapter load is what lets a new deployment join an already-warm base pool
        # instead of booting its own container.
        if self.enable_lora and not getattr(self, "_kev_checkpoint", ""):
            _os.environ["VLLM_ALLOW_RUNTIME_LORA_UPDATING"] = "1"
            manifest = Path(full_path) / BASE_MANIFEST
            # A rewritten FP8 dir has no manifest. The sealed base still does,
            # and tests stub read_base_manifest without writing the file.
            if manifest.is_file():
                base_model = read_base_manifest(Path(full_path))["repo"]
            elif source_repo:
                base_model = source_repo
            else:
                base_model = read_base_manifest(Path(full_path))["repo"]

        from modal_shared.modelfam import resolve
        from modal_shared.serving.args import (
            VllmServeContext,
            build_vllm_args,
            multimodal_text_only_args,
        )
        from modal_shared.serving.capacity import GPU_VRAM_GB, sequence_cap_for_checkpoint
        from modal_shared.serving.speculative import (
            VLLM_MTP_TOKENS,
            draft_for,
            draft_volume_path,
            mtp_for,
        )

        spec = resolve(base_model or self.model_name)
        draft_model = ""
        draft_tokens = 0
        bf16 = (quantization or "bf16") in ("bf16", "none", "")
        vram_gb = GPU_VRAM_GB.get(getattr(self, "gpu_type", ""), 0)
        # An FP8 merged checkpoint stays on the base; the head and the drafts are BF16.
        mtp = mtp_for(base_model) if bf16 else None
        found = None if mtp or not bf16 else draft_for(base_model, vram_gb=vram_gb or None)
        if found:
            repo, draft_tokens = found
            draft_model = draft_volume_path(WEIGHTS_MOUNT, repo)
            if not (Path(draft_model) / "config.json").is_file():
                raise RuntimeError(
                    f"DFlash draft {repo} is not on the weights volume ({draft_model})"
                )
        cap = (
            None
            if getattr(self, "_kev_checkpoint", "")
            or engine in {"sglang_kev", "qev", "clef2", "gavel"}
            else sequence_cap_for_checkpoint(
                Path(full_path), vram_gb=vram_gb, max_model_len=self.max_model_len
            )
        )
        # 0 means one full sequence does not fit; still admit one so the boot error is vLLM's.
        max_num_seqs = MAX_CONCURRENT_INPUTS if cap is None else max(1, cap)
        print(
            f"[{engine}] Serving {full_path} "
            f"(quantization={quantization!r} base_model={base_model!r} "
            f"tool_parser={spec.tool_call_parser} family={spec.key} "
            f"max_num_seqs={max_num_seqs} vram_gb={vram_gb})"
        )
        if engine == "clef2":
            cmd = clef2_serve_command(
                model_path=full_path,
                adapter_path=getattr(self, "_clef2_adapter", ""),
                max_model_len=self.max_model_len,
                port=VLLM_PORT,
            )
        elif engine == "gavel":
            cmd = gavel_serve_command(
                model_path=full_path,
                adapter_path=getattr(self, "_gavel_adapter", ""),
                max_model_len=self.max_model_len,
                port=VLLM_PORT,
            )
        elif engine == "qev":
            from modal_shared.serving.decision_http import qev_serve_command

            cmd = qev_serve_command(
                model_path=full_path,
                served_name=self.model_name,
                max_model_len=self.max_model_len,
                port=VLLM_PORT,
            )
        elif getattr(self, "_kev_checkpoint", "") or engine == "sglang_kev":
            from modal_shared.serving.decision_http import decision_sglang_command

            cmd = decision_sglang_command(
                model_path=getattr(self, "_kev_checkpoint", "") or full_path,
                max_model_len=self.max_model_len,
                port=VLLM_PORT,
            )
        elif engine.startswith("sglang"):
            from modal_shared.serving.sglang import build_sglang_args

            # gpt-oss has no thinking-off switch. The parser keeps analysis out of content.
            lora_targets = spec.sglang_serve_lora_targets or spec.lora_target_modules or ""
            builder = build_sglang_args
            if spec.sglang_args_module:
                import importlib

                builder = importlib.import_module(spec.sglang_args_module).build_args
            cmd = builder(
                model_path=full_path,
                served_name=self.model_name,
                port=VLLM_PORT,
                draft_model=draft_model,
                draft_tokens=draft_tokens,
                mtp=mtp,
                tool_call_parser=spec.tool_call_parser,
                reasoning_parser=spec.reasoning_parser or "",
                gpu_type=getattr(self, "gpu_type", ""),
                model=base_model,
                enable_lora=self.enable_lora,
                max_lora_rank=self.max_lora_rank,
                lora_target_modules=lora_targets,
                max_model_len=self.max_model_len,
                max_running_requests=max_num_seqs,
            )
        else:
            cmd = build_vllm_args(
                VllmServeContext(
                    model_path=full_path,
                    model_name=self.model_name,
                    max_model_len=self.max_model_len,
                    port=VLLM_PORT,
                    max_num_seqs=max_num_seqs,
                    quantization=quantization,
                    base_model=base_model,
                    enable_lora=self.enable_lora,
                    max_lora_rank=self.max_lora_rank,
                    gpu_type=getattr(self, "gpu_type", ""),
                    draft_model=draft_model,
                    draft_tokens=draft_tokens,
                    mtp_tokens=VLLM_MTP_TOKENS if mtp else 0,
                ),
                spec,
                stream_weights=".fp8-scales" not in full_path,
            )
            if self.snapshot_weights:
                if not self.enable_lora:
                    raise ValueError("Snapshot workers require shared-base LoRA mode")
                cmd += [
                    "--enable-sleep-mode",
                    "--distributed-executor-backend",
                    "modal_shared.serving.snapshot.SnapshotExecutor",
                    "--worker-extension-cls",
                    "modal_shared.serving.weights.SharedBaseWeights",
                ]
            elif getattr(self, "snapshot_engine", False):
                cmd.append("--enable-sleep-mode")
            if "--chat-template" in cmd:
                print(f"[vLLM] Using checkpoint chat template: {full_path}/chat_template.jinja")

            text_only = _is_text_only_finetune_of_multimodal_base(
                base_model,
                full_path,
                self.model_name,
                folding=bool(_os.environ.get("OVERMIND_FOLD_ADAPTER")),
            )
            if text_only:
                print(f"[vLLM] {base_model!r}/{self.model_name!r} serving language-model-only")
                cmd += multimodal_text_only_args()

        print(f"Starting {engine}:", " ".join(cmd))
        if getattr(self, "direct_vllm", False) and _os.environ.get("INFERENCE_API_KEY"):
            # The public tunnel hits this port. The key is not part of the logged command.
            cmd += ["--api-key", _os.environ["INFERENCE_API_KEY"]]
        self._serve_command = cmd
        # List form (no shell) so JSON kwargs like --default-chat-template-kwargs
        # are not mangled by the shell.
        self._journal.emit("starting_engine_process")
        launch_env = _serve_process_env(engine, spec)
        if _os.environ.get("OVERMIND_FOLD_ADAPTER"):
            from modal_shared.serving.merge import fold_process_env

            launch_env = fold_process_env(launch_env)
        self._sglang_admin_key = (launch_env or {}).get("SGLANG_ADMIN_API_KEY", "")
        engine_log = open("/tmp/overmind-engine.log", "wb")  # noqa: SIM115
        self._proc = subprocess.Popen(  # noqa: S603
            cmd, env=launch_env, stdout=engine_log, stderr=subprocess.STDOUT
        )
        self._proc._overmind_log = engine_log  # type: ignore[attr-defined]
        _wait_for_vllm(proc=self._proc, journal=self._journal)
        boot_lora = getattr(self, "_boot_lora_path", "")
        if boot_lora:
            _load_boot_lora(
                name=self._boot_lora_name,
                path=boot_lora,
                admin_key=self._sglang_admin_key,
            )
        if getattr(self, "snapshot_engine", False):
            # Level 1 copies weights into CPU memory so the snapshot keeps them.
            # Level 2 discards the weights, and the next container has nothing to wake.
            _vllm_control("/sleep?level=1")
            print("[vLLM] slept engine for snapshot", flush=True)
        elif getattr(self, "direct_vllm", False):
            # No snapshot, so nothing runs wake(). The tunnel has to open here.
            self._open_direct()

    def wake(self) -> None:
        if not getattr(self, "snapshot_engine", False) or getattr(self, "_startup_error", None):
            return
        print("[vLLM] waking snapshot", flush=True)
        try:
            _vllm_control("/wake_up?tags=weights")
            _vllm_control("/wake_up?tags=kv_cache")
            _wait_for_vllm(proc=getattr(self, "_proc", None))
            self._open_direct()
        except Exception as error:
            self._fail_startup(error)
            return
        print("[vLLM] snapshot restore ready", flush=True)

    def _open_direct(self) -> None:
        if getattr(self, "_tunnel", None) is not None or not getattr(self, "direct_vllm", False):
            return
        # A parametrized web endpoint 303s and drops POST. A port forward does not.
        self._tunnel_cm = modal.forward(VLLM_PORT)
        self._tunnel = self._tunnel_cm.__enter__()
        # Its whole life serves the one deployment it was started for.
        container_meter.METER.configure(
            type(self).__name__,
            cpu=getattr(self, "meter_cpu", None),
            memory_gib=getattr(self, "meter_memory_gib", None),
            ref=f"served_model:{self.model_name}",
        )

    @modal.method()
    def direct_url(self) -> str:
        err = getattr(self, "_startup_error", None)
        if err:
            raise RuntimeError(err)
        tunnel = getattr(self, "_tunnel", None)
        if tunnel is None:
            raise RuntimeError("Dedicated tunnel did not open.")
        return tunnel.url

    @modal.exit()
    def shutdown(self) -> None:
        if hasattr(self, "_proc") and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self._proc.kill()

    async def _ensure_adapter(self, name: str, rel_path: str) -> None:
        """Register an adapter with the running engine, once per container.

        Called on the request path because a shared base pool cannot know its adapters at
        startup. Loading is ~0.3-2 s against a 100-200 s container boot, and only the first
        request for a given adapter pays it.
        """
        import asyncio

        import httpx

        if name in self._loaded_adapters:
            return
        if self._adapter_lock is None:
            self._adapter_lock = asyncio.Lock()
        async with self._adapter_lock:
            if name in self._loaded_adapters:
                return
            # Reload sees adapters published after boot. vLLM keeps the safetensors
            # file mapped, and Modal rejects reload while that file is open on the volume.
            await weights_vol.reload.aio()
            source = Path(WEIGHTS_MOUNT) / rel_path
            staged = Path("/tmp/overmind-adapters") / source.name
            if staged.exists():
                shutil.rmtree(staged)
            staged.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(source, staged)
            engine = str(getattr(self, "engine", "vllm"))
            headers: dict = {}
            if engine.startswith("sglang"):
                from modal_shared.serving.sglang import normalize_sglang_adapter

                spec = _adapter_spec(
                    getattr(self, "model_path", ""),
                    getattr(self, "base_identity", "") or "",
                )
                keep_targets = spec.sglang_adapter_targets or spec.lora_target_modules or ""
                normalize_sglang_adapter(staged, keep_targets=keep_targets)
                load_url = f"http://localhost:{VLLM_PORT}/load_lora_adapter"
                payload = {"lora_name": name, "lora_path": str(staged)}
                if spec.sglang_process_env:
                    import importlib

                    headers = getattr(
                        importlib.import_module(spec.sglang_process_env), "admin_headers", dict
                    )()
                # The server process and this caller do not share an import-time secret.
                key = _server_admin_key(getattr(self, "_proc", None)) or str(
                    getattr(self, "_sglang_admin_key", "") or ""
                )
                if key:
                    headers["Authorization"] = f"Bearer {key}"
            else:
                load_url = f"http://localhost:{VLLM_PORT}/v1/load_lora_adapter"
                payload = lora_load_request(name, str(staged))
            try:
                async with httpx.AsyncClient(timeout=300) as client:
                    resp = await client.post(load_url, json=payload, headers=headers)
            except httpx.ConnectError as exc:
                tail = _engine_log_tail(getattr(self, "_proc", None))
                raise RuntimeError(f"engine is not listening: {exc}\n{tail[-1500:]}") from exc
            text = resp.text or ""
            # vLLM answers 400 "has already been loaded" when another container in this pool
            # got there first, which is success as far as the caller is concerned.
            if resp.status_code == 200 or "already been loaded" in text:
                self._loaded_adapters.add(name)
                print(f"[vLLM] adapter {name!r} ready from {staged}")
                return
            raise RuntimeError(
                f"loading adapter {name!r} from {staged} failed: {resp.status_code} {text[:300]}"
            )

    @modal.method()
    @_metered
    async def infer(
        self,
        *,
        method: str,
        path: str,
        body: bytes,
        headers: dict,
        adapter: tuple[str, str] | None = None,
        operation_stream: str = "",
    ) -> dict:
        """RPC entry point for the InferenceAPIServer proxy, returning
        ``{"status": int, "headers": dict, "body": bytes}``.

        ``adapter`` is a ``(served_name, weights-relative path)`` pair for shared-base mode.
        vLLM selects that name as ``model``. SGLang applies it only from ``lora_path``.

        Modal RPC rather than HTTP: ``@modal.asgi_app()`` on a parametrized class dispatches
        through a 303 redirect, which mandates GET and so loses a POST. ``@modal.enter()`` blocks
        here until vLLM is healthy, so the caller never handles redirect chains.
        """
        import httpx

        journal = Journal(operation_stream) if operation_stream else None
        if journal:
            await asyncio.to_thread(journal.emit, "worker_ready")

        self._ensure_ready()

        if path not in {
            "/health",
            "/v1/models",
            "/v1/chat/completions",
            "/v1/completions",
            "/v1/systemone",
        }:
            raise ValueError("Only inference endpoints may be proxied")

        if adapter:
            if journal:
                await asyncio.to_thread(journal.emit, "loading_adapter", model_id=adapter[0])
            await self._ensure_adapter(adapter[0], adapter[1])
            if journal:
                await asyncio.to_thread(journal.emit, "adapter_ready", model_id=adapter[0])

        try:
            body = _request_body(self, path, body, adapter)
        except ValueError as exc:
            return {
                "status": 400,
                "headers": {"content-type": "application/json"},
                "body": json.dumps(
                    {"error": {"message": str(exc), "type": "invalid_request_error"}}
                ).encode(),
            }
        url = f"http://localhost:{VLLM_PORT}{path}"
        safe_headers = _local_vllm_headers(self, headers)
        async with httpx.AsyncClient(timeout=300) as client:
            if journal:
                await asyncio.to_thread(journal.emit, "generating")
            resp = await client.request(method=method, url=url, headers=safe_headers, content=body)
        if journal:
            await asyncio.to_thread(
                journal.emit,
                "response_received",
                error_code=None if resp.status_code == 200 else "inference_rejected",
            )
        return {
            "status": resp.status_code,
            "headers": dict(resp.headers),
            "body": _visible_completion(self.model_path, resp.content),
        }

    @modal.method()
    @_metered
    async def infer_stream(
        self,
        *,
        method: str,
        path: str,
        body: bytes,
        headers: dict,
        adapter: tuple[str, str] | None = None,
    ):
        """Streaming counterpart to ``infer``: yields one ``{"status", "headers"}`` frame, then
        raw response bytes as vLLM emits them.

        ``infer`` returns ``resp.content``, which does not resolve until generation finishes, so
        a streaming client sees the whole body at once and time-to-first-token equals total
        latency. Everything else about the two paths is identical.
        """
        import httpx

        self._ensure_ready()

        if path not in {"/v1/chat/completions", "/v1/completions"}:
            raise ValueError("Only completion endpoints may be streamed")

        if adapter:
            await self._ensure_adapter(adapter[0], adapter[1])

        try:
            body = _request_body(self, path, body, adapter)
        except ValueError as exc:
            yield {"status": 400, "headers": {"content-type": "application/json"}}
            yield json.dumps(
                {"error": {"message": str(exc), "type": "invalid_request_error"}}
            ).encode()
            return
        url = f"http://localhost:{VLLM_PORT}{path}"
        safe_headers = _local_vllm_headers(self, headers)
        async with (
            httpx.AsyncClient(timeout=300) as client,
            client.stream(method, url, headers=safe_headers, content=body) as resp,
        ):
            yield {"status": resp.status_code, "headers": dict(resp.headers)}
            async for chunk in resp.aiter_bytes():
                yield _visible_completion(self.model_path, chunk)

    @modal.method()
    def shutdown_self(self) -> None:
        """Tears this container down ~3 s after the RPC returns, releasing the GPU.

        SIGTERM alone is not enough: vLLM's engine subprocess does not exit cleanly from it, and
        its torch.distributed teardown then retries a broken-pipe TCPStore write once a second
        forever, flooding the app log stream. Kill the vLLM child first, then escalate.
        """
        import os
        import signal
        import threading

        def _do_exit() -> None:
            time.sleep(3)
            proc = getattr(self, "_proc", None)
            if proc is not None and proc.poll() is None:
                print("[shutdown_self] killing vLLM child")
                proc.kill()
            print("[shutdown_self] sending SIGTERM")
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(10)
            print("[shutdown_self] still alive — SIGKILL")
            os.kill(os.getpid(), signal.SIGKILL)

        threading.Thread(target=_do_exit, daemon=True).start()
        print("[shutdown_self] container will exit in ~3 s")


def _api(self):
    return _make_worker_health_app()


class _SharedBaseVLLMWorker(_BaseVLLMWorker):
    base_identity: str = modal.parameter(default="")
    snapshot_weights = True

    def _control(self, path: str, payload=None):
        request = urllib.request.Request(
            f"http://127.0.0.1:{VLLM_PORT}{path}",
            data=json.dumps(payload).encode() if payload is not None else b"",
            headers={"content-type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=WORKER_TIMEOUT_SECONDS) as response:
                body = response.read()
                return json.loads(body) if body else None
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode(errors="replace")[:800]
            raise RuntimeError(f"{path} returned {exc.code}: {detail}") from exc

    def _base_rpc(self, method, *args):
        response = self._control("/collective_rpc", {"method": method, "args": list(args)})
        if not isinstance(response, dict) or len(response.get("results", [])) != 1:
            raise RuntimeError("Expected exactly one shared-base worker result")
        return response["results"][0]

    def _verify_base_identity(self):
        manifest = read_base_manifest(Path(WEIGHTS_MOUNT) / self.model_path)
        if manifest["identity"] != self.base_identity:
            raise RuntimeError("Base revision changed; refusing to reuse this snapshot")

    @modal.enter(snap=True)
    def startup(self) -> None:
        self._snapshot_origin = uuid.uuid4().hex
        self._startup_error = None
        try:
            weights_vol.reload()
            self._verify_base_identity()
            self._start()
            if self._startup_error:
                return
            try:
                artifacts_vol.reload()
                self._journal.emit("preparing_snapshot_artifact", base_identity=self.base_identity)
                self._artifact = self._base_rpc(
                    "prepare_shared_base", ARTIFACTS_MOUNT, self.base_identity, self._serve_command
                )
                artifacts_vol.commit()
                self._journal.emit(
                    "snapshot_artifact_ready", artifact_identity=self._artifact.get("identity")
                )
            except Exception as error:
                print(f"[vLLM] shared-base snapshot skipped: {error}")
                self._live_engine = True
                self._journal.emit("snapshot_skipped")
                return
            try:
                self._control("/sleep?level=2")
            except RuntimeError as error:
                # An HTTP error means the server refused sleep and is still serving.
                print(f"[vLLM] shared-base snapshot skipped: {error}")
                self._live_engine = True
                self._journal.emit("snapshot_skipped")
                return
            except Exception as error:
                # The request may have landed. Do not admit an engine that dropped its weights.
                self._fail_startup(error)
                return
            print(
                json.dumps(
                    {
                        "event": "shared_base_snapshot",
                        "origin": self._snapshot_origin,
                        "artifact": self._artifact,
                    }
                ),
                flush=True,
            )
        except Exception as error:
            self._fail_startup(error)

    @modal.enter(snap=False)
    def restore(self) -> None:
        self._start_journal()
        self._journal.emit("refreshing_volumes")
        self._runtime = uuid.uuid4().hex
        self._loaded_adapters = set()
        self._adapter_lock = None
        started = time.monotonic()
        self._restore_metrics = {}
        if self._startup_error or getattr(self, "_live_engine", False):
            if getattr(self, "_live_engine", False):
                try:
                    _wait_for_vllm(proc=getattr(self, "_proc", None))
                except Exception as error:
                    self._fail_startup(error)
            return
        try:
            weights_vol.reload()
            self._verify_base_identity()
            artifacts_vol.reload()
            self._journal.emit("allocating_weight_memory")
            self._control("/wake_up?tags=weights")
            progress_path = f"/tmp/overmind-restore-{self._runtime}.json"
            stopped = threading.Event()

            def observe_restore():
                previous = None
                while not stopped.wait(1):
                    try:
                        progress = json.loads(Path(progress_path).read_text())
                    except (OSError, ValueError):
                        continue
                    if progress != previous:
                        self._journal.emit("restoring_weights", **progress)
                        previous = progress

            observer = threading.Thread(target=observe_restore, daemon=True)
            observer.start()
            self._journal.emit("restoring_weights")
            try:
                self._restore_metrics = self._base_rpc("restore_shared_base", progress_path)
            finally:
                stopped.set()
                observer.join(timeout=5)
            self._journal.emit(
                "restored_weights",
                completed=self._restore_metrics["bytes"],
                total=self._restore_metrics["bytes"],
                unit="bytes",
                parameters=self._restore_metrics["parameters"],
            )
            self._journal.emit("allocating_kv_cache")
            self._control("/wake_up?tags=kv_cache")
            self._journal.emit("checking_engine_health")
            _wait_for_vllm(proc=self._proc)
            self._journal.emit("engine_ready", base_identity=self.base_identity)
            self._restore_metrics.update(
                restore_to_ready_s=time.monotonic() - started, ready_at=time.time()
            )
            print(
                json.dumps(
                    {
                        "event": "shared_base_ready",
                        "origin": self._snapshot_origin,
                        "runtime": self._runtime,
                        **self._restore_metrics,
                    }
                ),
                flush=True,
            )
        except Exception as error:
            self._fail_startup(error)

    @modal.method()
    def startup_info(self) -> dict:
        self._ensure_ready()
        return {
            "origin": self._snapshot_origin,
            "runtime": self._runtime,
            "artifact": self._artifact,
            "observed_at": time.time(),
            "task_id": os.environ.get("MODAL_TASK_ID"),
            "loaded_adapters": sorted(self._loaded_adapters),
            **self._restore_metrics,
        }


def _wants_stream(body: bytes) -> bool:
    """Streaming is decided from the request, not the response: the RPC shape has to be
    picked before the worker is called."""
    try:
        payload = json.loads(body)
    except (ValueError, TypeError):
        return False
    return isinstance(payload, dict) and bool(payload.get("stream"))


async def stream_with_keepalive(chunks, interval_s=15, *, sse=True):
    pending = None
    first = True
    status = 200
    rejected_body = bytearray()
    error = b'{"error":{"message":"Inference backend error.","type":"server_error"}}'
    ping = b": \n\n" if sse else b"\n"
    try:
        yield ping
        while True:
            pending = asyncio.ensure_future(anext(chunks))
            while not (await asyncio.wait({pending}, timeout=interval_s))[0]:
                yield ping
            try:
                chunk = pending.result()
            except StopAsyncIteration:
                if first:
                    raise RuntimeError("Worker returned no response") from None
                if status != 200:
                    if is_context_limit_error(status, bytes(rejected_body)):
                        error = json.dumps(
                            {
                                "error": {
                                    "message": CONTEXT_BUDGET_MESSAGE,
                                    "type": "invalid_request_error",
                                    "code": "context_length_exceeded",
                                }
                            }
                        ).encode()
                    raise RuntimeError(f"Worker returned HTTP {status}") from None
                return
            if first:
                first = False
                status = chunk["status"]
            elif status != 200:
                if len(rejected_body) + len(chunk) > 65536:
                    raise RuntimeError("Worker error response exceeds the inspection limit")
                rejected_body.extend(chunk)
            else:
                yield chunk
    except Exception as exc:
        print(f"[proxy-stream-error] {type(exc).__name__}: {exc}")
        # Headers were sent before GPU allocation; late failures use the body error contract.
        yield b"data: " + error + b"\n\n" if sse else error
        if sse:
            yield b"data: [DONE]\n\n"
    finally:
        if pending is not None:
            pending.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await pending
        await chunks.aclose()


def _normalize_model_blob(*parts: str) -> str:
    """Lowercase + unify separators so qwen3.5 / qwen3_5 / qwen3-5 all match."""
    return " ".join(parts).lower().replace("_", "-").replace(".", "-")


def _is_text_only_finetune_of_multimodal_base(
    base_model: str, full_path: str, model_name: str = "", *, folding: bool = False
) -> bool:
    """Detection must not rest on ``.meta.json``'s ``base_model`` alone: older registers wrote it
    empty, which skipped ``--language-model-only`` and crash-looped vLLM on a missing
    ``preprocessor_config.json``. ``model_name`` and config.json are checked too."""
    import json as _json
    import os as _os

    from modal_shared.modelfam import is_natively_multimodal_blob

    # A folded text adapter serves the base snapshot, which still has the vision
    # processor. vLLM then inits the tower and exits. Bolt's id does not say
    # gemma, so the processor file is the signal.
    if folding and (
        is_natively_multimodal_blob(base_model, model_name)
        or _os.path.exists(f"{full_path}/preprocessor_config.json")
        or _os.path.exists(f"{full_path}/processor_config.json")
    ):
        return True

    # Qwen-VL / Gemma4 ship preprocessor_config.json; Muse ships processor_config.json.
    if _os.path.exists(f"{full_path}/preprocessor_config.json") or _os.path.exists(
        f"{full_path}/processor_config.json"
    ):
        return False

    if is_natively_multimodal_blob(base_model, model_name):
        return True

    cfg_path = f"{full_path}/config.json"
    if not _os.path.exists(cfg_path):
        return False
    try:
        with open(cfg_path) as f:
            cfg = _json.load(f)
    except Exception:
        return False

    arches = " ".join(cfg.get("architectures") or []).lower()
    # Qwen3_5ForConditionalGeneration / Qwen3VLForConditionalGeneration, …
    if "forconditionalgeneration" in arches.replace("_", ""):
        return True
    mtype = _normalize_model_blob(str(cfg.get("model_type") or ""))
    return is_natively_multimodal_blob(mtype)


# Modal fixes the container spec at class-definition time, so a separate class per
# GPU type is required even though the logic is identical. Only gpu and
# scaledown_window differ, so the rest lives in one dict rather than six copies.
_WORKER_KWARGS = {
    "secrets": [inference_secret],
    "volumes": _volume_mounts,
    "timeout": WORKER_TIMEOUT_SECONDS,
    "max_containers": MAX_CONTAINERS_PER_MODEL,
    # Broken cold starts (missing weights, OOM) must not be retried: retries are what
    # turn a single bad param-set into hanging inputs and workers.
    "retries": modal.Retries(max_retries=0),
    "enable_memory_snapshot": False,
}

_worker_concurrency = modal.concurrent(
    max_inputs=MAX_CONCURRENT_INPUTS,
    target_inputs=TARGET_CONCURRENT_INPUTS,
)

_SCALEDOWN = {
    "short": SCALEDOWN_WINDOW_SECONDS,
    "large": LARGE_SCALEDOWN_WINDOW_SECONDS,
}


def _register_worker(
    cls_name: str,
    gpu_type: str,
    serve_image: str,
    *,
    lora=False,
    target_app=None,
    pin_resources=False,
    max_containers: int | None = None,
    owner=None,
    image_override=None,
    snapshot=True,
    engine="vllm",
    runtime_lora: bool = False,
    memory: int | None = None,
    cpu: float | None = None,
    ephemeral_disk: int | None = 524288,
    concurrent: bool = True,
    omit_memory_snapshot: bool = False,
    web: bool = True,
    bare: bool = False,
) -> None:
    bucket, default_len = GPU_TIER[gpu_type]
    image = image_override or (LORA_SERVE_IMAGES if lora else SERVE_IMAGES)[serve_image]
    # Default is the snapshot-restore floor. A smaller request is for a class that
    # does not snapshot: L4 will not place 128 GiB, and the input stays pending.
    memory_mib = WORKER_MEMORY_MIB[gpu_type] if memory is None else memory
    cpu_count = 8 if cpu is None else cpu
    parameters = {
        "__annotations__": {
            "model_path": str,
            "model_name": str,
            "max_model_len": int,
            "enable_lora": bool,
            "max_lora_rank": int,
        },
        "model_path": modal.parameter(),
        "model_name": modal.parameter(),
        "max_model_len": modal.parameter(default=default_len),
        "enable_lora": modal.parameter(default=runtime_lora or lora),
        "max_lora_rank": modal.parameter(default=16),
        "gpu_type": gpu_type,
        # What Modal bills at least, read by the container meter.
        "meter_cpu": cpu_count if lora or pin_resources else None,
        "meter_memory_gib": memory_mib / 1024 if lora or pin_resources else None,
    }
    if runtime_lora:
        parameters["__annotations__"]["base_identity"] = str
        parameters["base_identity"] = modal.parameter(default="")
    if lora:
        parameters["__annotations__"]["base_identity"] = str
        parameters["base_identity"] = modal.parameter(default="")
    else:
        # Modal discovers hooks separately by snapshot phase across the entire MRO.
        # A post-snapshot hook on the common base would also run for LoRA restores.
        # Dedicated containers snapshot the slept engine, so startup runs before the
        # snapshot and wake runs after every restore.
        parameters["engine"] = engine
        # snap=False is not the same as omitting snap: an explicit False does not place.
        startup_enter = modal.enter(snap=True) if pin_resources and snapshot else modal.enter()
        parameters["startup"] = startup_enter(_BaseVLLMWorker.startup)
        if pin_resources:
            parameters["direct_vllm"] = True
            # Empty serves the base. A path folds that one adapter while the shards are read.
            parameters["__annotations__"]["adapter_path"] = str
            parameters["adapter_path"] = modal.parameter(default="")
            if snapshot:
                parameters["__annotations__"]["snapshot_engine"] = bool
                parameters["snapshot_engine"] = modal.parameter(default=True)
                parameters["wake"] = modal.enter(snap=False)(_BaseVLLMWorker.wake)
    # A parametrized ASGI app does not place on L4 once memory is reserved.
    # Dedicated traffic uses the port forward, not this URL.
    if web:
        parameters["api"] = modal.asgi_app()(_api)
    cls = type(
        cls_name,
        (_SharedBaseVLLMWorker if lora else _BaseVLLMWorker,),
        parameters,
    )
    # A reserved memory plus the shared input target does not place on L4.
    if concurrent:
        cls = _worker_concurrency(cls)
    worker_kwargs = (
        {
            "secrets": [inference_secret],
            "volumes": _volume_mounts,
            "timeout": 1800,
            "retries": 0,
        }
        if bare
        else {**_WORKER_KWARGS}
    )
    if max_containers is not None and not bare:
        worker_kwargs["max_containers"] = max_containers
    # An explicit enable_memory_snapshot=False does not place on L4 once memory
    # is reserved. Leaving the flag unset does.
    if omit_memory_snapshot:
        worker_kwargs.pop("enable_memory_snapshot", None)
    published = (target_app or app).cls(
        gpu=gpu_type,
        scaledown_window=_SCALEDOWN[bucket],
        image=image,
        **{
            **worker_kwargs,
            **(
                {
                    "cpu": cpu_count,
                    # Restore maps the saved process while rebuilding it. Below this the
                    # container is SIGKILL'd (137) and Modal retries with a cold boot.
                    "memory": memory_mib,
                    "volumes": {**_volume_mounts, ARTIFACTS_MOUNT: artifacts_vol},
                    "enable_memory_snapshot": True,
                    "experimental_options": {"enable_gpu_snapshot": True},
                }
                if lora
                else (
                    {
                        "cpu": cpu_count,
                        "memory": memory_mib,
                        # Modal rejects a GPU snapshot below this disk floor.
                        "ephemeral_disk": 524288,
                        "enable_memory_snapshot": True,
                        "experimental_options": {"enable_gpu_snapshot": True},
                    }
                    if pin_resources and snapshot
                    else (
                        {
                            "cpu": cpu_count,
                            "memory": memory_mib,
                            # Reserving 512 GiB does not place on L4. Omit it when the
                            # checkpoint is read from the weights volume.
                            **({"ephemeral_disk": ephemeral_disk} if ephemeral_disk else {}),
                        }
                        if pin_resources
                        else {}
                    )
                )
            ),
        },
    )(cls)
    (owner if owner is not None else globals())[cls_name] = published


def _register_qev_dedicated(cls_name: str, gpu_type: str, target_app, owner) -> None:
    """Base Labs merged checkpoints. The class body matches Kev; the engine is OneJev."""

    def startup(self) -> None:
        self.snapshot_weights = False
        self.engine = "qev"
        self.direct_vllm = True
        self.gpu_type = gpu_type
        self.meter_cpu = 2
        self.meter_memory_gib = {"L4": 32, "L40S": 64}.get(gpu_type, 64)
        for name in (
            "_startup_inner",
            "_open_direct",
            "_fail_startup",
            "_ensure_ready",
            "_start_journal",
        ):
            setattr(self, name, getattr(_BaseVLLMWorker, name).__get__(self, _BaseVLLMWorker))
        _BaseVLLMWorker._start(self)

    cls = type(
        cls_name,
        (),
        {
            "__annotations__": {
                "model_path": str,
                "model_name": str,
                "max_model_len": int,
                "enable_lora": bool,
                "max_lora_rank": int,
                "adapter_path": str,
                "snapshot_engine": bool,
            },
            "model_path": modal.parameter(),
            "model_name": modal.parameter(),
            "max_model_len": modal.parameter(default=2048),
            "enable_lora": modal.parameter(default=False),
            "max_lora_rank": modal.parameter(default=16),
            "adapter_path": modal.parameter(default=""),
            "snapshot_engine": modal.parameter(default=False),
            "gpu_type": gpu_type,
            "startup": modal.enter()(startup),
            "infer": modal.method()(_metered(_qev_infer)),
            "direct_url": modal.method()(_qev_direct_url),
            "shutdown": modal.exit()(_qev_shutdown),
        },
    )
    from modal_shared.images.serve import SERVE_IMAGES
    from modal_shared.stacks import SERVE_QEV

    owner[cls_name] = target_app.cls(
        image=SERVE_IMAGES[SERVE_QEV],
        gpu=gpu_type,
        memory={"L4": 32768, "L40S": 65536}.get(gpu_type, 65536),
        cpu=2,
        timeout=1800,
        retries=0,
        volumes=_volume_mounts,
        secrets=[inference_secret],
        scaledown_window=120,
    )(cls)


def _register_clef2_dedicated(cls_name: str, gpu_type: str, target_app, owner) -> None:
    """Clef-2 base plus LoRA. The n-gram table stays on CPU, so the host needs the extra RAM."""

    def startup(self) -> None:
        self.snapshot_weights = False
        self.engine = "clef2"
        self.direct_vllm = True
        self.gpu_type = gpu_type
        self.meter_cpu = 2
        self.meter_memory_gib = 128
        for name in (
            "_startup_inner",
            "_open_direct",
            "_fail_startup",
            "_ensure_ready",
            "_start_journal",
        ):
            setattr(self, name, getattr(_BaseVLLMWorker, name).__get__(self, _BaseVLLMWorker))
        _BaseVLLMWorker._start(self)

    cls = type(
        cls_name,
        (),
        {
            "__annotations__": {
                "model_path": str,
                "model_name": str,
                "max_model_len": int,
                "enable_lora": bool,
                "max_lora_rank": int,
                "adapter_path": str,
                "snapshot_engine": bool,
            },
            "model_path": modal.parameter(),
            "model_name": modal.parameter(),
            "max_model_len": modal.parameter(default=2048),
            "enable_lora": modal.parameter(default=False),
            "max_lora_rank": modal.parameter(default=16),
            "adapter_path": modal.parameter(default=""),
            "snapshot_engine": modal.parameter(default=False),
            "gpu_type": gpu_type,
            "startup": modal.enter()(startup),
            "infer": modal.method()(_metered(_qev_infer)),
            "direct_url": modal.method()(_qev_direct_url),
            "shutdown": modal.exit()(_qev_shutdown),
        },
    )
    owner[cls_name] = target_app.cls(
        image=SERVE_IMAGES[SERVE_CLEF2],
        gpu=gpu_type,
        memory=131072,
        cpu=2,
        timeout=1800,
        retries=0,
        volumes=_volume_mounts,
        secrets=[inference_secret],
        scaledown_window=120,
    )(cls)


def _register_gavel_dedicated(cls_name: str, gpu_type: str, target_app, owner) -> None:
    """Gavel base plus the saved readout adapter."""

    def startup(self) -> None:
        self.snapshot_weights = False
        self.engine = "gavel"
        self.direct_vllm = True
        self.gpu_type = gpu_type
        self.meter_cpu = 2
        self.meter_memory_gib = 64
        for name in (
            "_startup_inner",
            "_open_direct",
            "_fail_startup",
            "_ensure_ready",
            "_start_journal",
        ):
            setattr(self, name, getattr(_BaseVLLMWorker, name).__get__(self, _BaseVLLMWorker))
        _BaseVLLMWorker._start(self)

    cls = type(
        cls_name,
        (),
        {
            "__annotations__": {
                "model_path": str,
                "model_name": str,
                "max_model_len": int,
                "enable_lora": bool,
                "max_lora_rank": int,
                "adapter_path": str,
                "snapshot_engine": bool,
            },
            "model_path": modal.parameter(),
            "model_name": modal.parameter(),
            "max_model_len": modal.parameter(default=2048),
            "enable_lora": modal.parameter(default=False),
            "max_lora_rank": modal.parameter(default=16),
            "adapter_path": modal.parameter(default=""),
            "snapshot_engine": modal.parameter(default=False),
            "gpu_type": gpu_type,
            "startup": modal.enter()(startup),
            "infer": modal.method()(_metered(_qev_infer)),
            "direct_url": modal.method()(_qev_direct_url),
            "shutdown": modal.exit()(_qev_shutdown),
        },
    )
    owner[cls_name] = target_app.cls(
        image=SERVE_IMAGES[SERVE_GAVEL],
        gpu=gpu_type,
        memory=65536,
        cpu=2,
        timeout=1800,
        retries=0,
        volumes=_volume_mounts,
        secrets=[inference_secret],
        scaledown_window=120,
    )(cls)


async def _qev_infer(
    self,
    *,
    method: str,
    path: str,
    body: bytes,
    headers: dict,
    adapter: tuple[str, str] | None = None,
    operation_stream: str = "",
) -> dict:
    import urllib.error

    del adapter, operation_stream
    self._ensure_ready()
    if path not in {"/health", "/v1/models", "/v1/systemone"}:
        raise ValueError("Only inference endpoints may be proxied")
    # The OneJev image does not install httpx. The probe is one request, so the
    # stdlib client is enough and a missing import must not fail the boot.
    request = urllib.request.Request(
        f"http://localhost:{VLLM_PORT}{path}",
        data=body or None,
        headers=_local_vllm_headers(self, headers),
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=300) as response:
            payload, status, headers_out = response.read(), response.status, dict(response.headers)
    except urllib.error.HTTPError as exc:
        payload, status, headers_out = exc.read(), exc.code, dict(exc.headers)
    return {"status": status, "headers": headers_out, "body": payload}


def _qev_direct_url(self) -> str:
    err = getattr(self, "_startup_error", None)
    if err:
        raise RuntimeError(err)
    tunnel = getattr(self, "_tunnel", None)
    if tunnel is None:
        raise RuntimeError("Dedicated tunnel did not open.")
    return tunnel.url


def _qev_shutdown(self) -> None:
    proc = getattr(self, "_proc", None)
    if proc is not None and proc.poll() is None:
        proc.terminate()
    tunnel = getattr(self, "_tunnel_cm", None)
    if tunnel is not None:
        tunnel.__exit__(None, None, None)


def _register_kev_dedicated(cls_name: str, gpu_type: str, target_app, owner) -> None:
    """A small class. The shared vLLM worker does not place on L4."""

    def startup(self) -> None:
        self.snapshot_weights = False
        self.engine = "sglang_kev"
        self.direct_vllm = True
        self.gpu_type = gpu_type
        self.meter_cpu = 2
        self.meter_memory_gib = {"L4": 32, "L40S": 64}.get(gpu_type, 64)
        for name in (
            "_startup_inner",
            "_open_direct",
            "_fail_startup",
            "_ensure_ready",
            "_start_journal",
        ):
            setattr(self, name, getattr(_BaseVLLMWorker, name).__get__(self, _BaseVLLMWorker))
        _BaseVLLMWorker._start(self)

    async def infer(
        self,
        *,
        method: str,
        path: str,
        body: bytes,
        headers: dict,
        adapter: tuple[str, str] | None = None,
        operation_stream: str = "",
    ) -> dict:
        import httpx

        del adapter, operation_stream
        self._ensure_ready()
        if path not in {
            "/health",
            "/v1/models",
            "/v1/chat/completions",
            "/v1/completions",
            "/v1/systemone",
        }:
            raise ValueError("Only inference endpoints may be proxied")
        async with httpx.AsyncClient(timeout=300) as client:
            resp = await client.request(
                method=method,
                url=f"http://localhost:{VLLM_PORT}{path}",
                headers=_local_vllm_headers(self, headers),
                content=body,
            )
        return {"status": resp.status_code, "headers": dict(resp.headers), "body": resp.content}

    def direct_url(self) -> str:
        err = getattr(self, "_startup_error", None)
        if err:
            raise RuntimeError(err)
        tunnel = getattr(self, "_tunnel", None)
        if tunnel is None:
            raise RuntimeError("Dedicated tunnel did not open.")
        return tunnel.url

    def shutdown(self) -> None:
        proc = getattr(self, "_proc", None)
        if proc is not None and proc.poll() is None:
            proc.terminate()
        tunnel = getattr(self, "_tunnel_cm", None)
        if tunnel is not None:
            tunnel.__exit__(None, None, None)

    cls = type(
        cls_name,
        (),
        {
            "__annotations__": {
                "model_path": str,
                "model_name": str,
                "max_model_len": int,
                "enable_lora": bool,
                "max_lora_rank": int,
                "adapter_path": str,
                "snapshot_engine": bool,
            },
            "model_path": modal.parameter(),
            "model_name": modal.parameter(),
            "max_model_len": modal.parameter(default=2048),
            "enable_lora": modal.parameter(default=True),
            "max_lora_rank": modal.parameter(default=16),
            "adapter_path": modal.parameter(default=""),
            "snapshot_engine": modal.parameter(default=False),
            "gpu_type": gpu_type,
            "startup": modal.enter()(startup),
            "infer": modal.method()(_metered(infer)),
            "direct_url": modal.method()(direct_url),
            "shutdown": modal.exit()(shutdown),
        },
    )
    owner[cls_name] = target_app.cls(
        image=dedicated_sglang_kev_image,
        gpu=gpu_type,
        memory={"L4": 32768, "L40S": 65536}.get(gpu_type, 65536),
        cpu=2,
        timeout=1800,
        retries=0,
        volumes=_volume_mounts,
        secrets=[inference_secret],
        scaledown_window=120,
    )(cls)


def register_dedicated_classes(target_app, owner) -> None:
    """One class per GPU on the dedicated app, including H100. Not the shared inference app."""
    for gpu_type in GPU_TIER:
        token = gpu_type.replace("-", "")
        # `{gpu}_vllm` is the serverless global. Modal loads classes by attribute.
        name = f"{token}_vllm_dedicated"
        slot = {}
        _register_worker(
            name,
            gpu_type,
            "vllm",
            target_app=target_app,
            pin_resources=True,
            max_containers=8,
            owner=slot,
            image_override=dedicated_vllm_image,
        )
        owner[name] = slot[name]
        sglang_name = f"{token}_sglang_dedicated"
        sglang_slot = {}
        _register_worker(
            sglang_name,
            gpu_type,
            "vllm",
            target_app=target_app,
            pin_resources=True,
            snapshot=False,
            engine="sglang",
            max_containers=8,
            owner=sglang_slot,
            image_override=dedicated_sglang_image,
        )
        owner[sglang_name] = sglang_slot[sglang_name]
        lfm3_name = f"{token}_vllm_lfm3_dedicated"
        lfm3_slot = {}
        _register_worker(
            lfm3_name,
            gpu_type,
            "vllm",
            target_app=target_app,
            pin_resources=True,
            snapshot=False,
            engine="vllm_lfm3",
            max_containers=8,
            owner=lfm3_slot,
            image_override=dedicated_vllm_lfm3_image,
        )
        owner[lfm3_name] = lfm3_slot[lfm3_name]
        minicpm_name = f"{token}_vllm_minicpm_dedicated"
        minicpm_slot = {}
        _register_worker(
            minicpm_name,
            gpu_type,
            "vllm",
            target_app=target_app,
            pin_resources=True,
            snapshot=False,
            engine="vllm_minicpm",
            max_containers=8,
            owner=minicpm_slot,
            image_override=dedicated_vllm_minicpm_image,
        )
        owner[minicpm_name] = minicpm_slot[minicpm_name]
        inkling_name = f"{token}_sglang_inkling_dedicated"
        inkling_slot = {}
        _register_worker(
            inkling_name,
            gpu_type,
            "vllm",
            target_app=target_app,
            pin_resources=True,
            snapshot=False,
            engine="sglang_inkling",
            max_containers=8,
            owner=inkling_slot,
            image_override=dedicated_sglang_inkling_image,
        )
        owner[inkling_name] = inkling_slot[inkling_name]
        qwen4_name = f"{token}_sglang_qwen4_dedicated"
        qwen4_slot = {}
        _register_worker(
            qwen4_name,
            gpu_type,
            "vllm",
            target_app=target_app,
            pin_resources=True,
            snapshot=False,
            engine="sglang_qwen4",
            max_containers=8,
            owner=qwen4_slot,
            image_override=dedicated_sglang_qwen4_image,
        )
        owner[qwen4_name] = qwen4_slot[qwen4_name]
        kev_name = f"{token}_sglang_kev_dedicated"
        _register_kev_dedicated(kev_name, gpu_type, target_app, owner)
        qev_name = f"{token}_qev_dedicated"
        _register_qev_dedicated(qev_name, gpu_type, target_app, owner)
        clef2_name = f"{token}_clef2_dedicated"
        _register_clef2_dedicated(clef2_name, gpu_type, target_app, owner)
        gavel_name = f"{token}_gavel_dedicated"
        _register_gavel_dedicated(gavel_name, gpu_type, target_app, owner)


for (_gpu, _serve_image), _cls_name in WORKER_CLS.items():
    if _serve_image in {"qev", "clef2"}:
        # Dedicated classes serve these images. A shared vLLM pool cannot load them.
        continue
    if _serve_image == "vllm":
        _register_worker(_cls_name, _gpu, _serve_image)
        _register_worker(
            worker_cls_name(_gpu, _serve_image, enable_lora=True), _gpu, _serve_image, lora=True
        )
        continue
    # SGLang shared pools load the adapter at request time. They do not snapshot.
    _register_worker(_cls_name, _gpu, _serve_image, engine=_serve_image)
    _register_worker(
        worker_cls_name(_gpu, _serve_image, enable_lora=True),
        _gpu,
        _serve_image,
        engine=_serve_image,
        runtime_lora=True,
    )

dedicated_app = modal.App("overmind-dedicated")
register_dedicated_classes(dedicated_app, globals())


@app.cls(
    image=api_server_image,
    secrets=[inference_secret],
    volumes={WEIGHTS_MOUNT: weights_vol},
    min_containers=1 if MODAL_ENVIRONMENT == "overmind-prod" else 0,
    scaledown_window=SCALEDOWN_WINDOW_SECONDS,
    # Proxy waits on worker.infer.remote through cold-start; 70B/72B first
    # load can exceed Modal's default 300s and return gateway 500s otherwise.
    timeout=WORKER_TIMEOUT_SECONDS,
)
@modal.concurrent(max_inputs=500)
class InferenceAPIServer:
    """CPU-only management + inference proxy. Routing (gpu / weights / max_model_len)
    arrives on each request from Django/Postgres — not a Volume JSON.

    Worker HTTP URLs are minted for Django to store; real chat goes through ``infer``
    RPC because parametrized ``@modal.asgi_app`` 303s lose POST.
    """

    def _resolve_worker_url(
        self,
        *,
        gpu_type: str,
        model_path: str,
        model_name: str,
        max_model_len: int,
        serve_image: str = "vllm",
    ) -> str:
        image = _serve_image_for(hinted=serve_image)
        return resolve_inference_url(
            gpu_type=gpu_type,
            model_path=model_path,
            model_name=model_name,
            max_model_len=max_model_len,
            environment=MODAL_ENVIRONMENT,
            serve_image=image,
        )

    @modal.method()
    def register_model(
        self,
        *,
        model_id: str,
        weights_path: str,
        max_model_len: int,
        gpu_type: str,
        tokenizer_name: str = "",
    ) -> str:
        """Mint the parametrized worker URL. Caller persists it in Postgres."""
        return self._resolve_worker_url(
            gpu_type=gpu_type,
            model_path=weights_path,
            model_name=model_id,
            max_model_len=max_model_len,
            serve_image=serve_image_key(tokenizer_name, model_id),
        )

    @modal.method()
    def delete_model(self, *, model_id: str, weights_path: str = "") -> None:  # noqa: ARG002
        import shutil

        if not weights_path:
            return
        dest = Path(weights_path)
        if dest.exists() and dest.is_relative_to(Path(WEIGHTS_MOUNT)):
            shutil.rmtree(dest, ignore_errors=True)
            weights_vol.commit()

    @modal.asgi_app()
    def api(self):
        import shutil

        from fastapi import Depends, FastAPI, HTTPException, Request
        from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
        from pydantic import BaseModel
        from starlette.responses import StreamingResponse

        api_key = os.environ.get("INFERENCE_API_KEY", "")

        def _verify(credentials: HTTPAuthorizationCredentials = Depends(HTTPBearer())):
            if api_key and credentials.credentials != api_key:
                raise HTTPException(status_code=403, detail="Invalid API key")

        fastapi_app = FastAPI(dependencies=[Depends(_verify)])

        class RegisterRequest(BaseModel):
            model_id: str
            weights_path: str
            max_model_len: int
            gpu_type: str
            tokenizer_name: str = ""

        @fastapi_app.get("/health")
        async def health():
            return {"status": "ok"}

        @fastapi_app.post("/models/register")
        async def register(req: RegisterRequest):
            url = self._resolve_worker_url(
                gpu_type=req.gpu_type,
                model_path=req.weights_path,
                model_name=req.model_id,
                max_model_len=req.max_model_len,
                serve_image=serve_image_key(req.tokenizer_name, req.model_id),
            )
            return {"model_id": req.model_id, "inference_url": url}

        @fastapi_app.delete("/models/{model_id}")
        async def delete(model_id: str, request: Request):
            routing = parse_routing_headers(dict(request.headers))
            weights_path = request.headers.get(WEIGHTS_PATH_HEADER, "") or (routing or {}).get(
                "weights_path", ""
            )
            if not weights_path:
                raise HTTPException(
                    status_code=400,
                    detail=f"Missing {WEIGHTS_PATH_HEADER} — Postgres holds the path",
                )
            dest = Path(weights_path)
            if dest.exists() and dest.is_relative_to(Path(WEIGHTS_MOUNT)):
                shutil.rmtree(dest, ignore_errors=True)
                weights_vol.commit()
            return {"deleted": model_id}

        # Proxies over Modal RPC, not HTTP — see ``_BaseVLLMWorker.infer``.
        @fastapi_app.api_route("/v1/{path:path}", methods=["GET", "POST"])
        async def proxy_inference(path: str, request: Request):
            model_id = None
            try:
                body_json = await request.json()
                model_id = body_json.get("model")
            except Exception:
                pass

            if not model_id:
                raise HTTPException(
                    status_code=400, detail="Could not determine model from request body"
                )

            routing = parse_routing_headers(dict(request.headers))
            if routing is None:
                raise HTTPException(
                    status_code=400,
                    detail="Missing routing headers (gpu type, weights path, max_model_len)",
                )

            rel_path = rel_weights_path(routing["weights_path"])
            serve_image = _serve_image_for(hinted=routing.get("serve_image") or "")
            # Shared-base mode: the pool is keyed by the base, so it is named after the base
            # rather than this model. Naming it after the model would give every adapter its
            # own pool and its own cold start, which is the thing this avoids.
            adapter_rel = rel_weights_path(routing.get("adapter_path") or "")
            adapter = (model_id, adapter_rel) if adapter_rel else None
            base_identity = (routing.get("base_identity") or "").strip()
            if adapter and not base_identity:
                base_identity = await _base_identity_aio(rel_path)
            try:
                worker, cls_name = _make_worker(
                    gpu_type=routing["gpu_type"],
                    model_path=rel_path,
                    model_name=base_pool_name(rel_path) if adapter else model_id,
                    max_model_len=routing["max_model_len"],
                    serve_image=serve_image,
                    enable_lora=bool(adapter),
                    max_lora_rank=routing.get("lora_rank") or 16,
                    base_identity=base_identity,
                )
            except ValueError as e:
                raise HTTPException(status_code=400, detail=str(e)) from e

            body = await request.body()
            _skip_hdr = {
                "host",
                "content-length",
                GPU_TYPE_HEADER.lower(),
                WEIGHTS_PATH_HEADER.lower(),
                MAX_MODEL_LEN_HEADER.lower(),
                SERVE_IMAGE_HEADER.lower(),
                ADAPTER_PATH_HEADER.lower(),
                LORA_RANK_HEADER.lower(),
                BASE_IDENTITY_HEADER.lower(),
            }
            headers = {k: v for k, v in request.headers.items() if k.lower() not in _skip_hdr}
            print(
                f"[proxy-rpc] {model_id} → {cls_name}(model_path={rel_path}"
                f"{f', adapter={adapter_rel}' if adapter else ''})"
            )

            stream = _wants_stream(body)

            async def chunks():
                kwargs = dict(
                    method=request.method,
                    path=f"/v1/{path}",
                    body=body,
                    headers=headers,
                    adapter=adapter,
                )
                if stream:
                    async for chunk in worker.infer_stream.remote_gen.aio(**kwargs):
                        yield chunk
                else:
                    result = await worker.infer.remote.aio(**kwargs)
                    yield {"status": result["status"], "headers": result["headers"]}
                    yield result["body"]

            return StreamingResponse(
                stream_with_keepalive(chunks(), sse=stream),
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
                media_type="text/event-stream" if stream else "application/json",
            )

        return fastapi_app


@app.function(
    image=api_server_image,
    volumes={WEIGHTS_MOUNT: weights_vol},
    timeout=5 * MINUTES,
)
def cleanup_job_weights(*, job_id: str) -> list[str]:
    """Delete one job's final + staging dirs so register re-runs download+FP8."""
    import shutil

    removed = []
    for path in (
        Path(WEIGHTS_MOUNT) / job_id,
        Path(WEIGHTS_MOUNT) / ".staging" / job_id,
    ):
        if path.exists():
            shutil.rmtree(path)
            removed.append(str(path))
    if removed:
        weights_vol.commit()
    return removed


@app.function(
    image=api_server_image, timeout=45 * MINUTES, retries=0, volumes={WEIGHTS_MOUNT: weights_vol}
)
def inference_request(request_id: str, payload: dict) -> dict:
    call_id = modal.current_function_call_id()
    modal.Dict.from_name(STORE, create_if_missing=True).put("request:" + request_id, call_id)
    journal = Journal("call:" + call_id)
    journal.emit("resolving_worker", provider_call_id=call_id)
    rel_path = rel_weights_path(payload["weights_path"])
    adapter_path = payload.get("adapter_path")
    worker, _ = _make_worker(
        gpu_type=payload["gpu_type"],
        model_path=rel_path,
        model_name=base_pool_name(rel_path) if adapter_path else payload["model_id"],
        max_model_len=payload["max_model_len"],
        serve_image=_serve_image_for(
            hinted=payload.get("serve_image")
            or serve_image_key(payload.get("base_model_id") or "", payload["model_id"])
        ),
        enable_lora=bool(adapter_path),
        max_lora_rank=payload.get("lora_rank") or 16,
    )
    started = time.monotonic()
    journal.emit("waiting_for_worker")
    response = worker.infer.remote(
        method="POST",
        path="/v1/chat/completions",
        body=json.dumps(
            {
                "model": payload["model_id"],
                "messages": payload["messages"],
                "temperature": payload["temperature"],
                "max_tokens": payload["max_tokens"],
            }
        ).encode(),
        headers={"content-type": "application/json", "x-request-id": request_id},
        adapter=(payload["model_id"], rel_weights_path(adapter_path)) if adapter_path else None,
        operation_stream="worker-call:" + call_id,
    )
    if response["status"] != 200:
        code = (
            "context_length_exceeded"
            if is_context_limit_error(response["status"], response["body"].decode(errors="replace"))
            else "inference_rejected"
        )
        journal.emit("failed", error_code=code)
        return {"error_code": code}
    value = json.loads(response["body"])
    if value.get("error"):
        return {"error_code": "inference_rejected"}
    choice = value["choices"][0]
    journal.emit("completed", elapsed_seconds=time.monotonic() - started)
    return {
        "content": choice["message"].get("content") or "",
        "usage": value.get("usage"),
        "finish_reason": choice.get("finish_reason"),
        "latency_ms": (time.monotonic() - started) * 1000,
    }


@app.function(
    image=api_server_image,
    # One cold start, which is ~30 min at the 72B end.
    timeout=45 * MINUTES,
    volumes={WEIGHTS_MOUNT: weights_vol},
)
def pre_warm(
    *,
    model_id: str,
    weights_path: str,
    gpu_type: str = "L4",
    max_model_len: int = 8192,
    adapter: tuple[str, str] | None = None,
    lora_rank: int = 0,
    base_model_id: str = "",
) -> None:
    """Boots the deployment once and leaves the container running. CPU-only, driving the GPU
    worker over Modal RPC.

    The single dummy call proves the checkpoint actually serves before the deployment is marked
    READY. Compile artifacts stay on the container disk. The container is left up — the
    scaledown window reclaims it — because a warm container is what makes the next request
    fast.

    For an adapter, ``weights_path`` is the shared base and the call additionally proves the
    adapter loads onto it. That usually costs seconds rather than a boot, because the base pool
    is often already serving another adapter.
    """
    journal = Journal("call:" + modal.current_function_call_id())
    journal.emit("resolving_worker")
    rel_path = rel_weights_path(weights_path)
    serve_image = _serve_image_for(hinted=serve_image_key(base_model_id, model_id))
    worker, _cls_name = _make_worker(
        gpu_type=gpu_type,
        model_path=rel_path,
        model_name=base_pool_name(rel_path) if adapter else model_id,
        max_model_len=max_model_len,
        serve_image=serve_image,
        enable_lora=bool(adapter),
        max_lora_rank=lora_rank or 16,
    )
    body = json.dumps(
        {
            "model": model_id,
            "messages": [{"role": "user", "content": "ping"}],
            "max_tokens": 1,
        }
    ).encode()
    started = time.monotonic()
    print(f"[pre_warm] {model_id} — boot + dummy request...")
    journal.emit("waiting_for_worker")
    result = worker.infer.remote(
        method="POST",
        path="/v1/chat/completions",
        body=body,
        headers={"content-type": "application/json"},
        adapter=tuple(adapter) if adapter else None,
        operation_stream="worker-call:" + modal.current_function_call_id(),
    )
    status = result["status"]
    print(f"[pre_warm] status={status} in {time.monotonic() - started:.0f}s")
    if status not in (200, 201):
        journal.emit("verification_failed", error_code="verification_rejected")
        raise RuntimeError(f"pre_warm inference failed: {status} {result['body'][:300]!r}")
    journal.emit("generation_verified", elapsed_seconds=time.monotonic() - started)
    print(f"[pre_warm] {model_id} done — leaving {gpu_type} container warm")
