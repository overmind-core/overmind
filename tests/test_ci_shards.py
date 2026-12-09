import importlib.util
from pathlib import Path

import pytest

pytestmark = pytest.mark.covers("topology")

_SCRIPT = Path(__file__).resolve().parents[1] / ".github/scripts/shard_tests.py"


def _shard():
    spec = importlib.util.spec_from_file_location("shard_tests", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_shards_cover_each_test_file_once():
    shard = _shard()
    files = shard.test_files()
    parts = [shard.shard_paths(files, number, 4) for number in range(1, 5)]
    flat = [path for part in parts for path in part]
    assert sorted(flat) == sorted(files)
    assert len(flat) == len(set(flat))
    assert all(parts)
