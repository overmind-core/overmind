from __future__ import annotations

import hashlib
import importlib.util
import sys
from pathlib import Path

import pytest

ASSETS = Path(__file__).resolve().parents[1] / "overbae" / "services" / "sft_assets"
QUALIFIED = "0e304cf7c6500e8bb59bef7e2afd2c6373f82596dfb3b57d1aa93c175e2dc3a3"

pytestmark = pytest.mark.covers("model-runtime")


def _load_tokenizer(monkeypatch, tmp_path: Path, *, version: str, digest: str):
    encoder = tmp_path / "joint_schema_model.py"
    encoder.write_text("def encode_record(*_args, **_kwargs):\n    return {'ok': True}\n")

    class Dist:
        def __init__(self):
            self.version = version

        def locate_file(self, _name):
            return encoder

    monkeypatch.setattr("importlib.metadata.distribution", lambda _name: Dist())
    monkeypatch.setattr(
        hashlib,
        "sha256",
        lambda _data: type("H", (), {"hexdigest": staticmethod(lambda: digest)})(),
    )
    spec = importlib.util.spec_from_file_location(
        "decision_tokenizer_under_test", ASSETS / "decision_tokenizer.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_decision_encoder_loads_on_the_gdn_unsloth(monkeypatch, tmp_path):
    module = _load_tokenizer(monkeypatch, tmp_path, version="2026.12.11", digest=QUALIFIED)
    assert module.encode_record() == {"ok": True}


def test_decision_encoder_rejects_a_different_hash(monkeypatch, tmp_path):
    with pytest.raises(ValueError, match="qualified Unsloth encoder"):
        _load_tokenizer(monkeypatch, tmp_path, version="2026.12.11", digest="0" * 64)
