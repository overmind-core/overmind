"""Print the test files for one CI shard. Every file lands on exactly one shard."""

from __future__ import annotations

import re
import sys
from pathlib import Path

_TEST_DEF = re.compile(r"^\s*def test_", re.M)
# A replay migrates history, so a def-count would stack those files on one shard.
_REPLAY_WEIGHT = 40


def test_files(tests: Path | None = None) -> list[Path]:
    root = tests or Path(__file__).resolve().parents[2] / "tests"
    return sorted(path for path in root.rglob("test_*.py") if "journeys" not in path.parts)


def weight(path: Path) -> int:
    text = path.read_text()
    count = len(_TEST_DEF.findall(text))
    if "scratch_database" in text:
        count += _REPLAY_WEIGHT
    return max(count, 1)


def shard_paths(files: list[Path], shard: int, count: int) -> list[Path]:
    ranked = sorted(files, key=lambda path: (-weight(path), path.as_posix()))
    buckets: list[list[Path]] = [[] for _ in range(count)]
    loads = [0] * count
    for path in ranked:
        index = min(range(count), key=loads.__getitem__)
        buckets[index].append(path)
        loads[index] += weight(path)
    return sorted(buckets[shard - 1])


def main() -> None:
    shard, count = int(sys.argv[1]), int(sys.argv[2])
    repo = Path(__file__).resolve().parents[2]
    for path in shard_paths(test_files(), shard, count):
        print(path.relative_to(repo).as_posix())


if __name__ == "__main__":
    main()
