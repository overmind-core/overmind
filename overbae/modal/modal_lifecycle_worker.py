"""``overmind-lifecycle``: list what this environment's Volumes hold, and remove named parts.

It decides nothing. ``lifecycle.plan`` does, outside Modal.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path

import modal

from modal_shared.images import attach_modelfam
from modal_shared.serving.artifacts import BASE_MANIFEST, BASE_USED
from modal_shared.serving.speculative import draft_for

ROOTS = {name: Path(f"/{name}") for name in ("weights", "training", "cache")}

app = modal.App("overmind-lifecycle")
image = attach_modelfam(
    modal.Image.debian_slim(python_version="3.12").pip_install("huggingface_hub>=0.34.0")
)
volumes = {
    "/weights": modal.Volume.from_name("overmind-weights", create_if_missing=True),
    "/training": modal.Volume.from_name("overmind-sft", create_if_missing=True),
    "/cache": modal.Volume.from_name("overmind-inference-artifacts", create_if_missing=True),
}
# Folders whose children are one item each. Every other folder of the weights Volume is a
# merged model.
SERVING_GROUPS = (".adapters", ".decisions", ".decision-serving")
WEIGHT_GROUPS = {
    ".drafts": "draft",
    ".fp8-scales": "scales",
    ".staging": "staging",
}
TRAINING_GROUPS = {"preparations": "preparation", "decision-evaluations": "evaluation"}
# The folders that hold the items are never an item.
PROTECTED = {
    (name,) for name in (".base_models", "runs", *SERVING_GROUPS, *WEIGHT_GROUPS, *TRAINING_GROUPS)
}


def _children(path: Path) -> list[Path]:
    return sorted(path.iterdir()) if path.is_dir() else []


def _measure(path: Path) -> tuple[int, float]:
    """Bytes under ``path`` and the newest mtime of its files."""
    newest = path.stat().st_mtime if path.is_file() else 0.0
    if path.is_file():
        return path.stat().st_size, newest
    size = 0
    for folder, _, names in os.walk(path):
        for name in names:
            try:
                stat = os.lstat(os.path.join(folder, name))
            except FileNotFoundError:
                continue
            size += stat.st_size
            newest = max(newest, stat.st_mtime)
    return size, newest or path.stat().st_mtime


def _used_at(path: Path) -> float:
    """A base and a cache entry carry a file that each use touches; the rest never change
    after they are written, so their newest file dates them."""
    for marker in (BASE_USED, BASE_MANIFEST, "current.json"):
        if (path / marker).is_file():
            return (path / marker).stat().st_mtime
    return _measure(path)[1]


def _item(root: Path, volume: str, kind: str, path: Path, **extra) -> dict:
    return {
        "volume": volume,
        "kind": kind,
        "path": str(path.relative_to(root)),
        "bytes": _measure(path)[0],
        "used_at": _used_at(path),
        **extra,
    }


def _base(root: Path, path: Path) -> dict:
    try:
        repo = json.loads((path / BASE_MANIFEST).read_text())["repo"]
    except (OSError, ValueError, KeyError):
        repo = path.name.replace("--", "/", 1)
    draft = draft_for(repo)
    name = draft[0].replace("/", "--") if draft else ""
    return _item(root, "weights", "base", path, repo=repo, draft=name)


def _serving(root: Path, path: Path) -> dict:
    """A serving copy, with the folder of the base it was trained on when it names one."""
    base = ""
    for name in ("decision.json", ".meta.json"):
        if (path / name).is_file():
            found = re.search(r"\.base_models/([A-Za-z0-9._-]+)", (path / name).read_text())
            base = found[1] if found else base
    return _item(root, "weights", "serving", path, base=base)


def survey(roots: dict[str, Path] = ROOTS) -> list[dict]:
    weights, training, cache = (roots[name] for name in ("weights", "training", "cache"))
    items = [_base(weights, path) for path in _children(weights / ".base_models") if path.is_dir()]
    for group in SERVING_GROUPS:
        items += [_serving(weights, path) for path in _children(weights / group)]
    for group, kind in WEIGHT_GROUPS.items():
        items += [_item(weights, "weights", kind, path) for path in _children(weights / group)]
    items += [
        _serving(weights, path)
        for path in _children(weights)
        if path.is_dir() and not path.name.startswith(".")
    ]
    for path in _children(training / "runs"):
        parts = {child.name: _measure(child)[0] for child in _children(path)}
        items.append(_item(training, "training", "run", path, parts=parts))
    for group, kind in TRAINING_GROUPS.items():
        items += [_item(training, "training", kind, path) for path in _children(training / group)]
    return items + [_item(cache, "cache", "cache", path) for path in _children(cache)]


def _on_hub(repo: str) -> bool:
    """Only a base Hugging Face still serves may go: a removed one has no other copy."""
    from huggingface_hub import HfApi

    try:
        info = HfApi(token=os.environ.get("HF_TOKEN") or None).model_info(repo)
    except Exception as exc:  # noqa: BLE001 — unknown is not available
        print(f"[lifecycle] {repo} not confirmed on Hugging Face: {type(exc).__name__}")
        return False
    return any(file.rfilename.endswith(".safetensors") for file in info.siblings or [])


def discard(
    removals: list[dict],
    roots: dict[str, Path] = ROOTS,
    on_hub=_on_hub,
    refresh=lambda volume: None,
) -> dict:
    """Remove each ``{volume, path, used_at, repo}``. An item used after the plan read it stays;
    ``used_at`` absent means its owner deleted it. A use in the seconds between the refresh
    and the removal is lost; whoever used a base then downloads it again on their retry."""
    freed, removed, kept = 0, [], []
    for entry in removals:
        path = roots[entry["volume"]] / entry["path"]
        parts = Path(entry["path"]).parts
        if not parts or ".." in parts or parts in PROTECTED or Path(entry["path"]).is_absolute():
            raise ValueError(f"Refusing to remove {entry['path']!r}")
        if entry.get("used_at") is not None:
            refresh(entry["volume"])
        if not path.exists():
            continue
        if entry.get("used_at") is not None and _used_at(path) > entry["used_at"] + 1:
            kept.append({"path": entry["path"], "reason": "used since the plan"})
            continue
        if entry.get("repo") and not on_hub(entry["repo"]):
            kept.append({"path": entry["path"], "reason": "not on Hugging Face"})
            continue
        freed += _measure(path)[0]
        shutil.rmtree(path) if path.is_dir() else path.unlink()
        removed.append(entry["path"])
    return {"removed": removed, "kept": kept, "bytes": freed}


@app.function(image=image, volumes=volumes, timeout=30 * 60, cpu=2, memory=2048)
def inventory() -> list[dict]:
    for volume in volumes.values():
        volume.reload()
    return survey()


@app.function(
    image=image,
    volumes=volumes,
    timeout=60 * 60,
    memory=2048,
    secrets=[modal.Secret.from_name("overmind-inference")],
)
def remove(removals: list[dict]) -> dict:

    def refresh(name):
        volumes[f"/{name}"].commit()
        volumes[f"/{name}"].reload()

    for name in ROOTS:
        refresh(name)
    result = discard(removals, refresh=refresh)
    for volume in volumes.values():
        volume.commit()
    return result
