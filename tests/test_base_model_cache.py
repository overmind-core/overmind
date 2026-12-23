from __future__ import annotations

import json
from pathlib import Path

import pytest

from modal_shared.serving.artifacts import restore_multimodal_sidecars
from overbae.modal import register_model
from overbae.modal.register_model import (
    _base_model_dir,
    _snapshot_is_complete,
    cached_base_ready,
    mark_cohere_text_channel_special,
    seal_ready_base,
    snapshot_missing_processor,
)

pytestmark = pytest.mark.covers("model-runtime")


def _shard(d: Path, name: str, size: int = 16) -> None:
    path = d / name
    if size <= 0:
        path.write_bytes(b"")
        return
    header = json.dumps({"w": {"dtype": "U8", "shape": [4], "data_offsets": [0, 4]}}).encode()
    path.write_bytes(len(header).to_bytes(8, "little") + header + b"\0\0\0\0")


def _write_sharded(d: Path, shards: list[str]) -> None:
    d.mkdir(parents=True, exist_ok=True)
    (d / "config.json").write_text(json.dumps({"model_type": "qwen2"}))
    (d / "model.safetensors.index.json").write_text(
        json.dumps({"weight_map": {f"layer.{i}.weight": s for i, s in enumerate(shards)}})
    )


def test_rejects_config_only(tmp_path: Path):
    d = tmp_path / "base"
    d.mkdir()
    (d / "config.json").write_text("{}")
    assert not _snapshot_is_complete(d)


def test_rejects_missing_shard(tmp_path: Path):
    d = tmp_path / "base"
    _write_sharded(d, ["a.safetensors", "b.safetensors"])
    _shard(d, "a.safetensors")  # b never landed
    assert not _snapshot_is_complete(d)


def test_rejects_zero_byte_shard(tmp_path: Path):
    d = tmp_path / "base"
    _write_sharded(d, ["a.safetensors", "b.safetensors"])
    _shard(d, "a.safetensors")
    _shard(d, "b.safetensors", size=0)
    assert not _snapshot_is_complete(d)


def test_rejects_in_flight_download(tmp_path: Path):
    d = tmp_path / "base"
    _write_sharded(d, ["a.safetensors"])
    _shard(d, "a.safetensors")
    (d / ".cache").mkdir()
    (d / ".cache" / "b.safetensors.incomplete").write_bytes(b"\0")
    assert not _snapshot_is_complete(d)


def test_accepts_complete_sharded(tmp_path: Path):
    d = tmp_path / "base"
    _write_sharded(d, ["a.safetensors", "b.safetensors"])
    _shard(d, "a.safetensors")
    _shard(d, "b.safetensors")
    assert _snapshot_is_complete(d)


def test_accepts_legacy_single_file_cache(tmp_path: Path):
    """No index (single-shard model) — must still count as cached."""
    d = tmp_path / "base"
    d.mkdir()
    (d / "config.json").write_text("{}")
    _shard(d, "model.safetensors")
    assert _snapshot_is_complete(d)


def test_kev_cache_needs_the_pointer_head(tmp_path: Path):
    d = tmp_path / "base"
    _write_sharded(d, ["a.safetensors"])
    _shard(d, "a.safetensors")
    assert not cached_base_ready(d, "jaredpalmer/kev-0.8b")
    assert cached_base_ready(d, "Qwen/Qwen2.5-0.5B-Instruct")
    (d / "head.pt").write_bytes(b"head")
    assert cached_base_ready(d, "jaredpalmer/kev-0.8b")


def test_repaired_kev_base_seals_the_pointer_head(tmp_path: Path):
    from modal_shared.serving.artifacts import seal_base

    d = tmp_path / "base"
    _write_sharded(d, ["a.safetensors"])
    _shard(d, "a.safetensors")
    first = seal_base(d, "jaredpalmer/kev-0.8b")
    assert "head.pt" not in first["files"]
    (d / "head.pt").write_bytes(b"head")
    repaired = seal_ready_base(d, "jaredpalmer/kev-0.8b")
    assert repaired["files"]["head.pt"]["size"] == 4
    assert repaired["identity"] != first["identity"]
    assert seal_ready_base(d, "jaredpalmer/kev-0.8b")["identity"] == repaired["identity"]


def test_rejects_a_truncated_shard(tmp_path: Path):
    d = tmp_path / "base"
    _write_sharded(d, ["a.safetensors"])
    header = json.dumps({"w": {"dtype": "U8", "shape": [8], "data_offsets": [0, 8]}}).encode()
    (d / "a.safetensors").write_bytes(len(header).to_bytes(8, "little") + header + b"\0\0")
    assert not _snapshot_is_complete(d)


def test_rejects_missing_dir(tmp_path: Path):
    assert not _snapshot_is_complete(tmp_path / "nope")


def test_fp8_snapshot_without_processor_files_is_not_reusable(tmp_path: Path):
    (tmp_path / "tokenizer_config.json").write_text(
        json.dumps({"processor_class": "Qwen3VLProcessor"})
    )
    assert snapshot_missing_processor(tmp_path)
    (tmp_path / "preprocessor_config.json").write_text("{}")
    assert not snapshot_missing_processor(tmp_path)


def test_fp8_restores_multimodal_processor_files(tmp_path: Path):
    src = tmp_path / "src"
    out = tmp_path / "out"
    src.mkdir()
    out.mkdir()
    (src / "config.json").write_text(
        json.dumps(
            {
                "model_type": "qwen3_5",
                "architectures": ["Qwen3_5ForConditionalGeneration"],
                "vision_config": {"depth": 1},
                "image_token_id": 1,
                "video_token_id": 2,
                "vision_start_token_id": 3,
                "vision_end_token_id": 4,
                "text_config": {"hidden_size": 4},
            }
        )
    )
    (src / "preprocessor_config.json").write_text("{}")
    (src / "processor_config.json").write_text("{}")
    (src / "video_preprocessor_config.json").write_text("{}")
    (out / "config.json").write_text(
        json.dumps(
            {
                "model_type": "qwen3_5",
                "architectures": ["Qwen3_5ForConditionalGeneration"],
                "text_config": {
                    "hidden_size": 4,
                    "quantization_config": {"quant_method": "compressed-tensors"},
                },
            }
        )
    )

    restore_multimodal_sidecars(src, out)

    assert (out / "preprocessor_config.json").is_file()
    assert (out / "processor_config.json").is_file()
    assert (out / "video_preprocessor_config.json").is_file()
    cfg = json.loads((out / "config.json").read_text())
    assert cfg["vision_config"] == {"depth": 1}
    assert cfg["image_token_id"] == 1
    assert cfg["video_token_id"] == 2
    assert cfg["vision_start_token_id"] == 3
    assert cfg["vision_end_token_id"] == 4
    assert cfg["text_config"]["quantization_config"]["quant_method"] == "compressed-tensors"


def test_fp8_restores_processor_files_from_the_base_when_merge_dropped_them(tmp_path: Path):
    base = tmp_path / "base"
    merged = tmp_path / "merged"
    out = tmp_path / "out"
    base.mkdir()
    merged.mkdir()
    out.mkdir()
    (base / "preprocessor_config.json").write_text("{}")
    (base / "processor_config.json").write_text("{}")
    (base / "video_preprocessor_config.json").write_text("{}")
    (base / "config.json").write_text(
        json.dumps(
            {
                "model_type": "qwen3_5",
                "text_config": {"hidden_size": 8},
                "vision_config": {"depth": 1},
                "image_token_id": 1,
            }
        )
    )
    (merged / "config.json").write_text(json.dumps({"model_type": "qwen3_5_text"}))
    (out / "config.json").write_text(
        json.dumps(
            {
                "model_type": "qwen3_5",
                "text_config": {"quantization_config": {"quant_method": "compressed-tensors"}},
            }
        )
    )

    restore_multimodal_sidecars(merged, out)
    restore_multimodal_sidecars(base, out)

    assert (out / "preprocessor_config.json").is_file()
    assert (out / "processor_config.json").is_file()
    cfg = json.loads((out / "config.json").read_text())
    assert cfg["vision_config"] == {"depth": 1}
    assert "text_config" not in cfg["text_config"]
    assert cfg["text_config"]["quantization_config"]["quant_method"] == "compressed-tensors"


def test_base_dir_is_flattened_repo_id():
    assert _base_model_dir("Qwen/Qwen2.5-72B-Instruct").name == "Qwen--Qwen2.5-72B-Instruct"


def test_base_fetch_does_not_import_weight_ops():
    text = Path(register_model.__file__).read_text()
    start = text.index("def fetch_base_model")
    body = text[start : text.index("\n@app.function", start)]
    assert "weight_ops" not in body
    assert "mark_cohere_text_channel_special" in body


def test_cohere_text_channel_markers_become_special(tmp_path: Path):
    (tmp_path / "tokenizer_config.json").write_text(
        json.dumps(
            {
                "added_tokens_decoder": {
                    "1": {"content": "<|START_TEXT|>", "special": False},
                    "2": {"content": "plain", "special": False},
                }
            }
        )
    )
    (tmp_path / "tokenizer.json").write_text(
        json.dumps({"added_tokens": [{"content": "<|END_TEXT|>", "special": False}]})
    )
    mark_cohere_text_channel_special(tmp_path)
    decoder = json.loads((tmp_path / "tokenizer_config.json").read_text())
    added = json.loads((tmp_path / "tokenizer.json").read_text())
    assert decoder["added_tokens_decoder"]["1"]["special"] is True
    assert decoder["added_tokens_decoder"]["2"]["special"] is False
    assert added["added_tokens"][0]["special"] is True
