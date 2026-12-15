"""Unsloth static FP8 uses scale names vLLM's per-tensor loader does not.

``weight_scale_inv`` and ``activation_scale`` are the multiply scales. vLLM's
``RowParallelLinear`` reads ``weight_scale`` and ``input_scale``. The rewritten
shards stay on the weights volume: the runai streamer rejects a mutable /tmp file.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

_RENAMES = (
    (".activation_scale", ".input_scale"),
    (".weight_scale_inv", ".weight_scale"),
)


def renamed_key(key: str) -> str:
    for old, new in _RENAMES:
        if key.endswith(old):
            return key[: -len(old)] + new
    return key


def _source_identity(source: Path) -> str:
    path = source / ".base-manifest.json"
    if not path.is_file():
        return ""
    try:
        identity = json.loads(path.read_text()).get("identity")
    except (OSError, ValueError):
        return ""
    return identity if isinstance(identity, str) else ""


def rewrite_unsloth_fp8(source: Path, dest: Path | None = None) -> Path:
    index_path = source / "model.safetensors.index.json"
    if not index_path.is_file():
        return source
    index = json.loads(index_path.read_text())
    weight_map = index.get("weight_map")
    if not isinstance(weight_map, dict):
        return source
    if not any(key != renamed_key(key) for key in weight_map):
        return source
    dest = dest or (source.parents[1] / ".fp8-scales" / source.name)
    ready = dest / "model.safetensors.index.json"
    identity = _source_identity(source)
    stamp = dest / ".source-identity"
    if identity and ready.is_file() and stamp.is_file() and stamp.read_text() == identity:
        cached = json.loads(ready.read_text()).get("weight_map") or {}
        if cached and not any(key != renamed_key(key) for key in cached):
            return dest
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    for path in source.iterdir():
        if (
            path.name.startswith(".")
            or path.suffix == ".safetensors"
            or path.name == "model.safetensors.index.json"
        ):
            continue
        target = dest / path.name
        if path.is_dir():
            shutil.copytree(path, target)
        else:
            shutil.copy2(path, target)
    from safetensors import safe_open
    from safetensors.torch import save_file

    new_map = {}
    for shard in sorted(set(weight_map.values())):
        kept = {}
        with safe_open(source / shard, framework="pt") as handle:
            for key in handle.keys():  # noqa: SIM118
                kept[renamed_key(key)] = handle.get_tensor(key)
        shard_path = dest / shard
        save_file(kept, shard_path)
        os.chmod(shard_path, 0o444)
    for key, shard in weight_map.items():
        new_map[renamed_key(key)] = shard
    index["weight_map"] = new_map
    ready.write_text(json.dumps(index))
    os.chmod(ready, 0o444)
    if identity:
        stamp.write_text(identity)
    return dest
